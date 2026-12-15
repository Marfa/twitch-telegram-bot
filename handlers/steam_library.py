"""Steam import via GaugeDB → release_watch / giveaway_watch alerts.

Releases: owned library + public wishlist, only future PC/Steam dates.
Discounts: public wishlist only, only games already out on PC/Steam.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes, ConversationHandler

import analytics
import beta as beta_features
import gaugedb
import premium as prem
from bot_helpers import _menu, reply_chat_id
from config import MAX_SUBSCRIPTIONS_PER_OWNER
from db import Database, SteamSync
from db.models import (
    GiveawayPlatformPref,
    GiveawayWatchPrefs,
    ReleasePlatformPref,
    ReleaseWatchPrefs,
    is_giveaway_watch_sub,
    is_release_watch_sub,
    parse_giveaway_watch_prefs,
    parse_release_watch_prefs,
)
from handlers.giveaway_watch import (
    canonicalize_igdb_platform_name,
    create_giveaway_watch_subscription,
    giveaways_feature_available,
)
from handlers.release_watch import create_release_subscription, load_game_release_dates
from i18n import DEFAULT_LOCALE, btn, gaugedb_attribution, igdb_attribution, t
from request_progress import request_progress
from twitch import TwitchClient

logger = logging.getLogger(__name__)

SteamImportKind = Literal["giveaway", "release"]

_SYNC_PERIOD_MIN = 1
_SYNC_PERIOD_MAX = 365
_DEFAULT_DAYS_BEFORE = 1
_DEFAULT_DEAL_CUT_MIN = 1  # any Steam discount ≥1% (+ free offers still match)
_MAX_LIBRARY_GAMES = 2000
_MAX_WISHLIST_GAMES = 5000


def _wz() -> dict[str, int]:
    from bot import STEAM_LIB_ID, STEAM_LIB_MODE, STEAM_LIB_SYNC_DAYS

    return {
        "STEAM_LIB_ID": STEAM_LIB_ID,
        "STEAM_LIB_MODE": STEAM_LIB_MODE,
        "STEAM_LIB_SYNC_DAYS": STEAM_LIB_SYNC_DAYS,
    }


def _user_lang(db: Database, user_id: int) -> str:
    return db.get_user_locale(user_id) or DEFAULT_LOCALE


def _cancel_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="steam:cancel"
                )
            ]
        ]
    )


def _mode_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("steam_import_mode_once", lang),
                    callback_data="steam:mode:once",
                )
            ],
            [
                InlineKeyboardButton(
                    t("steam_import_mode_sync", lang),
                    callback_data="steam:mode:sync",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="steam:cancel"
                )
            ],
        ]
    )


def _next_sync_iso(days: int, *, from_dt: datetime | None = None) -> str:
    base = from_dt or datetime.now(timezone.utc)
    return (base + timedelta(days=max(0, int(days)))).isoformat()


def _is_pc_or_steam_platform(name: str) -> bool:
    n = str(name or "")
    if "steam" in n.casefold():
        return True
    return "pc" in canonicalize_igdb_platform_name(n)


def _steam_future_pc_platforms(
    all_dates: list[dict[str, Any]],
    *,
    now: int,
) -> list[ReleasePlatformPref]:
    """Future PC/Steam dates only — never console ports or date_unknown.

    Owned Steam games are already out on PC; console-only future dates must not
    create release watches (Dome Keeper Switch / Inzoi PS5 class of bug).
    """
    future: list[ReleasePlatformPref] = []
    for row in all_dates:
        try:
            date_ts = int(row["date"])
            pid = int(row["platform_id"])
        except (TypeError, ValueError, KeyError):
            continue
        if date_ts <= now:
            continue
        name = str(row.get("platform_name") or row.get("human") or "")
        if not _is_pc_or_steam_platform(name):
            continue
        future.append(
            ReleasePlatformPref(
                platform_id=pid,
                platform_name=name or f"#{pid}",
                date=date_ts,
                human=str(row.get("human") or ""),
            )
        )
    return future


def _game_already_released(
    game: dict[str, Any],
    all_dates: list[dict[str, Any]],
    *,
    now: int,
) -> bool:
    """True when the game is already out on PC/Steam.

    Discount watches only track released games, so unknown dates and console
    ports are not enough: a PC/Steam date (or the first release date when the
    dump has no platform rows) must be in the past.
    """
    pc_dates: list[int] = []
    for row in all_dates:
        try:
            date_ts = int(row["date"])
        except (TypeError, ValueError, KeyError):
            continue
        name = str(row.get("platform_name") or row.get("human") or "")
        if not _is_pc_or_steam_platform(name):
            continue
        pc_dates.append(date_ts)
    if pc_dates:
        return min(pc_dates) <= now
    frd = game.get("first_release_date")
    if frd is None:
        return False
    try:
        return int(frd) <= now
    except (TypeError, ValueError):
        return False


def _steam_pc_platform_prefs(
    db: Database, game_id: int
) -> list[GiveawayPlatformPref]:
    out: list[GiveawayPlatformPref] = []
    for p in db.igdb_platforms_for_game(game_id):
        name = str(p.get("platform_name") or "")
        if not _is_pc_or_steam_platform(name):
            continue
        try:
            pid = int(p["platform_id"])
        except (TypeError, ValueError, KeyError):
            continue
        out.append(
            GiveawayPlatformPref(platform_id=pid, platform_name=name or "PC")
        )
    return out


def _merge_candidates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedupe by IGDB id (library + wishlist can hold the same game)."""
    merged: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for item in items:
        try:
            gid = int(item["igdb_game_id"])
        except (TypeError, ValueError, KeyError):
            continue
        if gid not in merged:
            row = dict(item)
            row["platforms"] = list(item.get("platforms") or [])
            merged[gid] = row
            order.append(gid)
            continue
        have = {p.platform_id for p in merged[gid]["platforms"]}
        for plat in item.get("platforms") or []:
            if plat.platform_id not in have:
                merged[gid]["platforms"].append(plat)
                have.add(plat.platform_id)
    return [merged[gid] for gid in order]


async def classify_library_games(
    db: Database,
    twitch: TwitchClient | None,
    steam_games: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Map owned Steam apps → IGDB; keep only games with a future PC/Steam date.

    Returns (release_candidates, unmapped_count).
    Each candidate: {igdb_game_id, game_name, steam_app_id, platforms, …}.
    """
    releases: list[dict[str, Any]] = []
    unmapped = 0
    seen_igdb: set[int] = set()
    now = int(time.time())
    for row in steam_games:
        try:
            app_id = int(row.get("appId"))
        except (TypeError, ValueError):
            continue
        gid = db.igdb_game_id_for_steam_app(app_id)
        if not gid or gid in seen_igdb:
            if not gid:
                unmapped += 1
            continue
        seen_igdb.add(gid)
        game = db.igdb_game_by_id(gid) or {
            "id": gid,
            "name": str(row.get("name") or f"App {app_id}"),
            "first_release_date": None,
        }
        name = str(game.get("name") or row.get("name") or f"#{gid}")
        dates = await load_game_release_dates(db, gid, twitch)
        plats = _steam_future_pc_platforms(dates, now=now)
        if not plats:
            continue
        releases.append(
            {
                "igdb_game_id": gid,
                "game_name": name,
                "steam_app_id": app_id,
                "dates": dates,
                "platforms": plats,
                "game": game,
            }
        )
    return releases, unmapped


async def classify_wishlist_games(
    db: Database,
    twitch: TwitchClient | None,
    wishlist_games: list[dict[str, Any]],
    *,
    want_giveaways: bool,
    want_releases: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Map wishlist apps → IGDB and split future releases / already released.

    Returns (release_candidates, discount_candidates, unmapped_count).
    """
    releases: list[dict[str, Any]] = []
    discounts: list[dict[str, Any]] = []
    unmapped = 0
    seen_igdb: set[int] = set()
    now = int(time.time())
    for row in wishlist_games:
        try:
            app_id = int(row.get("appId"))
        except (TypeError, ValueError):
            continue
        gid = db.igdb_game_id_for_steam_app(app_id)
        if not gid or gid in seen_igdb:
            if not gid:
                unmapped += 1
            continue
        seen_igdb.add(gid)
        game = db.igdb_game_by_id(gid) or {
            "id": gid,
            "name": str(row.get("name") or f"App {app_id}"),
            "first_release_date": None,
        }
        name = str(game.get("name") or row.get("name") or f"#{gid}")
        dates = await load_game_release_dates(db, gid, twitch)
        item = {
            "igdb_game_id": gid,
            "game_name": name,
            "steam_app_id": app_id,
            "dates": dates,
            "game": game,
        }
        plats = _steam_future_pc_platforms(dates, now=now)
        if want_releases and plats:
            releases.append({**item, "platforms": plats})
            continue
        if want_giveaways and _game_already_released(game, dates, now=now):
            discounts.append(item)
    return releases, discounts, unmapped


def _app_ids_from_rows(rows: list[dict[str, Any]]) -> set[int]:
    out: set[int] = set()
    for row in rows:
        try:
            out.add(int(row.get("appId")))
        except (TypeError, ValueError):
            continue
    return out


async def _collect_candidates(
    db: Database,
    twitch: TwitchClient | None,
    steam_id: str,
    lang: str,
    *,
    kind: SteamImportKind,
) -> dict[str, Any]:
    """Fetch GaugeDB sources for one import kind and classify them.

    Releases: owned library + wishlist (future PC/Steam dates).
    Discounts: wishlist only (games already out on PC/Steam).
    """
    country = gaugedb.default_country(lang=lang)
    statuses: list[str] = []
    failed = ""
    library_count = 0
    wishlist_count = 0
    releases: list[dict[str, Any]] = []
    discounts: list[dict[str, Any]] = []
    unmapped = 0
    lib_status = ""
    wish_status = ""
    library_app_ids: set[int] = set()
    wishlist_app_ids: set[int] = set()

    if kind == "release":
        lib_status, library_games = await asyncio.to_thread(
            gaugedb.iter_player_games,
            steam_id,
            country=country,
            max_games=_MAX_LIBRARY_GAMES,
        )
        if lib_status in ("ready", "partial"):
            statuses.append(lib_status)
            library_count = len(library_games)
            library_app_ids = _app_ids_from_rows(library_games)
            lib_releases, lib_unmapped = await classify_library_games(
                db, twitch, library_games
            )
            releases.extend(lib_releases)
            unmapped += lib_unmapped
        else:
            failed = lib_status or "unavailable"

    wish_status, wishlist_games = await asyncio.to_thread(
        gaugedb.iter_player_wishlist,
        steam_id,
        max_games=_MAX_WISHLIST_GAMES,
    )
    if wish_status in ("ready", "partial"):
        statuses.append(wish_status)
        wishlist_count = len(wishlist_games)
        wishlist_app_ids = _app_ids_from_rows(wishlist_games)
        wl_releases, wl_discounts, wl_unmapped = await classify_wishlist_games(
            db,
            twitch,
            wishlist_games,
            want_giveaways=(kind == "giveaway"),
            want_releases=(kind == "release"),
        )
        releases.extend(wl_releases)
        discounts.extend(wl_discounts)
        unmapped += wl_unmapped
    elif not failed:
        failed = wish_status or "unavailable"

    return {
        "status_ok": bool(statuses),
        "status": statuses[0] if statuses else (failed or "unavailable"),
        "lib_status": lib_status,
        "wish_status": wish_status,
        "library_app_ids": library_app_ids,
        "wishlist_app_ids": wishlist_app_ids,
        "library": library_count,
        "wishlist": wishlist_count,
        "releases": _merge_candidates(releases),
        "discounts": discounts,
        "unmapped": unmapped,
    }


def _steam_app_id_for_prefs(
    db: Database,
    *,
    steam_app_id: int | None,
    igdb_game_id: int,
) -> int | None:
    if steam_app_id is not None and int(steam_app_id) > 0:
        return int(steam_app_id)
    aid = gaugedb.steam_app_id_for_igdb_game(db, int(igdb_game_id))
    if not aid:
        return None
    try:
        return int(aid)
    except (TypeError, ValueError):
        return None


def _prune_steam_origin_watches(
    db: Database,
    user_id: int,
    *,
    kind: SteamImportKind,
    keep_app_ids: set[int],
    to_cart: bool,
) -> list[str]:
    """Delete steam-imported watches whose Steam app left the ready keep set."""
    removed_names: list[str] = []
    for sub in db.get_subscriptions_by_owner(user_id):
        if kind == "giveaway":
            if not is_giveaway_watch_sub(sub):
                continue
            prefs = parse_giveaway_watch_prefs(sub.giveaway_watch_prefs)
        else:
            if not is_release_watch_sub(sub):
                continue
            prefs = parse_release_watch_prefs(sub.release_watch_prefs)
        if not prefs or not prefs.from_steam_sync:
            continue
        app_id = _steam_app_id_for_prefs(
            db,
            steam_app_id=prefs.steam_app_id,
            igdb_game_id=int(prefs.igdb_game_id),
        )
        if app_id is None or app_id in keep_app_ids:
            continue
        name = str(prefs.game_name or "").strip() or f"#{prefs.igdb_game_id}"
        if db.delete_subscription(sub.id, user_id, to_cart=to_cart):
            removed_names.append(name)
    return removed_names


async def import_steam_library_alerts(
    bot: Any,
    db: Database,
    user_id: int,
    lang: str,
    steam_id: str,
    *,
    kind: SteamImportKind,
    enabled: bool = False,
    twitch: TwitchClient | None = None,
    prune_missing: bool = False,
) -> dict[str, Any]:
    """Fetch Steam data and create matching watches. Returns counters.

    When ``prune_missing`` is True, steam-origin watches whose appId is absent
    from a *ready* GaugeDB response are deleted (private/errors never prune).
    """
    stats: dict[str, Any] = {
        "kind": kind,
        "library": 0,
        "wishlist": 0,
        "giveaway_imported": 0,
        "giveaway_skipped": 0,
        "release_imported": 0,
        "release_skipped": 0,
        "limited": 0,
        "unmapped": 0,
        "removed": 0,
        "removed_names": [],
        "status_ok": 0,
        "library_status": "",
    }
    if not gaugedb.api_configured():
        stats["library_status"] = "unavailable"
        return stats
    if kind == "giveaway" and not giveaways_feature_available(db, user_id):
        stats["library_status"] = "giveaways_unavailable"
        return stats
    data = await _collect_candidates(db, twitch, steam_id, lang, kind=kind)
    stats["library_status"] = data["status"]
    stats["library"] = data["library"]
    stats["wishlist"] = data["wishlist"]
    stats["unmapped"] = data["unmapped"]
    if not data["status_ok"]:
        return stats
    stats["status_ok"] = 1

    owned = len(db.get_subscriptions_by_owner(user_id))
    remaining = max(0, MAX_SUBSCRIPTIONS_PER_OWNER - owned)

    async def _maybe_enable(login: str) -> bool:
        if not enabled:
            return False
        return await prem.may_enable_subscription_async(
            bot, db, user_id, twitch_username=login
        )

    if kind == "giveaway":
        for item in data["discounts"]:
            if remaining <= 0:
                stats["limited"] += 1
                continue
            try:
                steam_app_id = int(item["steam_app_id"])
            except (TypeError, ValueError, KeyError):
                steam_app_id = None
            prefs = GiveawayWatchPrefs(
                igdb_game_id=int(item["igdb_game_id"]),
                game_name=str(item["game_name"]),
                platforms=_steam_pc_platform_prefs(db, int(item["igdb_game_id"])),
                deal_cut_min=_DEFAULT_DEAL_CUT_MIN,
                from_steam_sync=True,
                steam_app_id=steam_app_id,
            )
            sub, status = await create_giveaway_watch_subscription(
                bot, db, user_id, lang, prefs=prefs, allow_duplicate=False
            )
            if status == "giveaway_watch_already_subscribed":
                stats["giveaway_skipped"] += 1
                continue
            if status in (
                "sub_limit",
                "giveaways_beta_required",
                "giveaway_watch_create_failed",
            ):
                if status == "sub_limit":
                    stats["limited"] += 1
                break
            if sub is None:
                continue
            want_on = await _maybe_enable(sub.twitch_username)
            if bool(sub.enabled) != want_on:
                db.update_subscription(
                    sub.id, user_id, enabled=want_on, mark_sync_edited=False
                )
            stats["giveaway_imported"] += 1
            remaining -= 1
        if prune_missing and data.get("wish_status") == "ready":
            # Wishlist-only source: never prune on private/errors.
            removed = _prune_steam_origin_watches(
                db,
                user_id,
                kind="giveaway",
                keep_app_ids=set(data.get("wishlist_app_ids") or ()),
                to_cart=beta_features.is_enabled(
                    db, user_id, "deleted-subscriptions-cart"
                ),
            )
            stats["removed"] = len(removed)
            stats["removed_names"] = removed
        return stats

    for item in data["releases"]:
        if remaining <= 0:
            stats["limited"] += 1
            continue
        try:
            steam_app_id = int(item["steam_app_id"])
        except (TypeError, ValueError, KeyError):
            steam_app_id = None
        prefs = ReleaseWatchPrefs(
            igdb_game_id=int(item["igdb_game_id"]),
            game_name=str(item["game_name"]),
            days_before=_DEFAULT_DAYS_BEFORE,
            platforms=list(item.get("platforms") or []),
            date_unknown=False,
            from_steam_sync=True,
            steam_app_id=steam_app_id,
        )
        sub, status = await create_release_subscription(
            bot, db, user_id, lang, prefs=prefs, allow_duplicate=False
        )
        if status == "release_already_subscribed":
            stats["release_skipped"] += 1
            continue
        if status == "sub_limit":
            stats["limited"] += 1
            break
        if sub is None:
            continue
        want_on = await _maybe_enable(sub.twitch_username)
        if bool(sub.enabled) != want_on:
            db.update_subscription(
                sub.id, user_id, enabled=want_on, mark_sync_edited=False
            )
        stats["release_imported"] += 1
        remaining -= 1

    # Releases use library ∪ wishlist. Prune only when every used source is ready
    # so a private wishlist or temporary library error cannot wipe watches.
    if prune_missing:
        lib_ready = data.get("lib_status") == "ready"
        wish_ready = data.get("wish_status") == "ready"
        if lib_ready and wish_ready:
            keep = set(data.get("library_app_ids") or ()) | set(
                data.get("wishlist_app_ids") or ()
            )
            removed = _prune_steam_origin_watches(
                db,
                user_id,
                kind="release",
                keep_app_ids=keep,
                to_cart=beta_features.is_enabled(
                    db, user_id, "deleted-subscriptions-cart"
                ),
            )
            stats["removed"] = len(removed)
            stats["removed_names"] = removed

    return stats


def _format_import_result(
    lang: str, kind: SteamImportKind, stats: dict[str, Any]
) -> str:
    if not stats.get("status_ok"):
        status = str(stats.get("library_status") or "unavailable")
        key = {
            "private": "steam_import_private",
            "rate_limited": "steam_import_rate_limited",
            "giveaways_unavailable": "giveaways_beta_required",
        }.get(status, "steam_import_failed")
        return t(key, lang)
    lines = [
        t(
            "steam_import_done",
            lang,
            library=stats.get("library", 0),
            wishlist=stats.get("wishlist", 0),
            unmapped=stats.get("unmapped", 0),
        )
    ]
    if kind == "giveaway":
        lines.append(
            t(
                "steam_import_giveaway_stats",
                lang,
                imported=stats.get("giveaway_imported", 0),
                skipped=stats.get("giveaway_skipped", 0),
            )
        )
        lines.append(
            t("steam_import_giveaway_hint", lang, cut=_DEFAULT_DEAL_CUT_MIN)
        )
    else:
        lines.append(
            t(
                "steam_import_release_stats",
                lang,
                imported=stats.get("release_imported", 0),
                skipped=stats.get("release_skipped", 0),
            )
        )
    if stats.get("limited"):
        lines.append(
            t("steam_import_limited", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        )
    removed_names = list(stats.get("removed_names") or [])
    if removed_names:
        lines.append(
            t(
                "steam_import_removed_note",
                lang,
                list=", ".join(removed_names),
            )
        )
    lines.append(igdb_attribution(lang))
    lines.append(gaugedb_attribution(lang))
    return "\n".join(lines)


def _import_prompt_key(kind: SteamImportKind) -> str:
    return "steam_import_prompt" if kind == "release" else "steam_import_prompt_discount"


async def start_steam_import(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    kind: SteamImportKind,
) -> int:
    """Entry: prompt for SteamID / profile URL."""
    query = update.callback_query
    user = update.effective_user
    if not user:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    chat_id = reply_chat_id(update)
    if kind == "giveaway" and not giveaways_feature_available(db, user.id):
        text = t("giveaways_beta_required", lang)
        if query:
            await query.answer()
            await query.edit_message_text(text)
        else:
            await context.bot.send_message(chat_id, text)
        return ConversationHandler.END
    if not gaugedb.api_configured():
        text = t("steam_import_unavailable", lang)
        if query:
            await query.answer()
            await query.edit_message_text(text)
        else:
            await context.bot.send_message(chat_id, text)
        return ConversationHandler.END
    if len(db.get_subscriptions_by_owner(user.id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        text = t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        if query:
            await query.answer()
            await query.edit_message_text(text)
        else:
            await context.bot.send_message(
                chat_id, text, reply_markup=_menu(lang, user.id)
            )
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["steam_import_kind"] = kind
    saved = db.get_steam_sync(user.id)
    hint = ""
    if saved and saved.steam_id:
        hint = "\n" + t("steam_import_saved_id", lang, steam_id=saved.steam_id)
    prompt = t(_import_prompt_key(kind), lang) + hint
    markup = _cancel_kb(lang)
    if query:
        await query.answer()
        try:
            await query.edit_message_text("✓")
        except BadRequest:
            pass
        await context.bot.send_message(
            chat_id,
            prompt,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    else:
        await context.bot.send_message(
            chat_id,
            prompt,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    analytics.capture(user.id, "steam_import_started", {"kind": kind})
    return _wz()["STEAM_LIB_ID"]


async def start_steam_import_giveaway(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    return await start_steam_import(update, context, kind="giveaway")


async def start_steam_import_release(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    return await start_steam_import(update, context, kind="release")


async def begin_steam_sync_from_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    kind: SteamImportKind,
) -> int:
    """Enable periodic Steam sync from My subscriptions checkbox.

    Asks for SteamID when missing, then sync period, then runs the first import.
    """
    query = update.callback_query
    user = update.effective_user
    if not user:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    chat_id = reply_chat_id(update)
    if not gaugedb.api_configured():
        text = t("steam_import_unavailable", lang)
        if query:
            await query.answer()
            await context.bot.send_message(chat_id, text)
        return ConversationHandler.END

    context.user_data["steam_import_kind"] = kind
    context.user_data["steam_sync_from_list"] = True
    context.user_data["steam_sync_pending"] = True
    context.user_data.pop("steam_preview", None)

    saved = db.get_steam_sync(user.id)
    if query:
        await query.answer()

    if saved and saved.steam_id:
        context.user_data["steam_id"] = saved.steam_id
        hint = t("steam_import_saved_id", lang, steam_id=saved.steam_id)
        await context.bot.send_message(
            chat_id,
            f"{hint}\n\n{t('steam_import_sync_days_prompt', lang)}",
            reply_markup=_cancel_kb(lang),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return _wz()["STEAM_LIB_SYNC_DAYS"]

    prompt = t(_import_prompt_key(kind), lang)
    await context.bot.send_message(
        chat_id,
        prompt,
        reply_markup=_cancel_kb(lang),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return _wz()["STEAM_LIB_ID"]


async def cancel_steam_import(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    if query:
        await query.answer()
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id if update.effective_user else 0
    lang = _user_lang(db, user_id) if user_id else DEFAULT_LOCALE
    context.user_data.clear()
    text = t("cancelled", lang)
    if query:
        try:
            await query.edit_message_text(text)
        except BadRequest:
            pass
    elif update.effective_message:
        await update.effective_message.reply_text(text)
    return ConversationHandler.END


async def receive_steam_id_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    db: Database = context.application.bot_data["db"]
    user = update.effective_user
    if not user or not update.effective_message:
        return ConversationHandler.END
    lang = _user_lang(db, user.id)
    kind: SteamImportKind = context.user_data.get("steam_import_kind") or "release"
    from_list = bool(context.user_data.get("steam_sync_from_list"))
    raw = (update.effective_message.text or "").strip()
    async with request_progress(context.bot, reply_chat_id(update), lang):
        steam_id = await asyncio.to_thread(gaugedb.resolve_steam_id64, raw)
        if not steam_id:
            await update.effective_message.reply_text(
                t("steam_import_id_invalid", lang),
                reply_markup=_cancel_kb(lang),
            )
            return _wz()["STEAM_LIB_ID"]
        profile = await asyncio.to_thread(gaugedb.get_player, steam_id)
        status = str((profile or {}).get("status") or "")
        if status == "private":
            await update.effective_message.reply_text(
                t("steam_import_private", lang),
                reply_markup=_cancel_kb(lang),
            )
            return _wz()["STEAM_LIB_ID"]
        data = None
        if not from_list:
            twitch: TwitchClient = context.application.bot_data["twitch"]
            data = await _collect_candidates(db, twitch, steam_id, lang, kind=kind)
    context.user_data["steam_id"] = steam_id
    context.user_data["steam_import_kind"] = kind

    # Checkbox enable path: skip once/sync picker, go straight to period.
    if from_list:
        context.user_data["steam_sync_pending"] = True
        await update.effective_message.reply_text(
            t("steam_import_sync_days_prompt", lang),
            reply_markup=_cancel_kb(lang),
        )
        return _wz()["STEAM_LIB_SYNC_DAYS"]

    assert data is not None
    if not data["status_ok"]:
        data_status = str(data.get("status") or "unavailable")
        key = {
            "private": "steam_import_private",
            "rate_limited": "steam_import_rate_limited",
        }.get(data_status, "steam_import_failed")
        await update.effective_message.reply_text(
            t(key, lang),
            reply_markup=_cancel_kb(lang),
        )
        return _wz()["STEAM_LIB_ID"]
    matches = (
        len(data["discounts"]) if kind == "giveaway" else len(data["releases"])
    )
    context.user_data["steam_preview"] = {
        "library": data["library"],
        "wishlist": data["wishlist"],
        "matches": matches,
        "unmapped": data["unmapped"],
    }
    name = ""
    if isinstance(profile, dict):
        p = profile.get("profile") if isinstance(profile.get("profile"), dict) else {}
        name = str(p.get("name") or "")
    kind_label = t(f"steam_import_kind_{kind}", lang)
    if kind == "giveaway":
        preview = t(
            "steam_import_preview_discount",
            lang,
            steam_id=steam_id,
            name=name or "—",
            wishlist=data["wishlist"],
            matches=matches,
            unmapped=data["unmapped"],
            kind_label=kind_label,
        )
    else:
        preview = t(
            "steam_import_preview",
            lang,
            steam_id=steam_id,
            name=name or "—",
            library=data["library"],
            wishlist=data["wishlist"],
            matches=matches,
            unmapped=data["unmapped"],
            kind_label=kind_label,
        )
    await update.effective_message.reply_text(
        preview,
        reply_markup=_mode_kb(lang),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return _wz()["STEAM_LIB_MODE"]


async def on_steam_import_mode(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    if not query or not update.effective_user:
        return ConversationHandler.END
    await query.answer()
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    lang = _user_lang(db, user_id)
    data = (query.data or "").strip()
    steam_id = str(context.user_data.get("steam_id") or "")
    kind: SteamImportKind = context.user_data.get("steam_import_kind") or "release"
    if not steam_id:
        await query.edit_message_text(t("steam_import_failed", lang))
        context.user_data.clear()
        return ConversationHandler.END
    context.user_data["steam_import_kind"] = kind
    if data == "steam:mode:sync":
        if not await prem.has_feature(context.bot, db, user_id, "twitch_sync"):
            from premium_handlers import open_premium_intent_screen

            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await open_premium_intent_screen(
                context.bot,
                user_id,
                lang,
                db,
                update=update,
                context=context,
                source="steam_import",
                feature="twitch_sync",
            )
            return ConversationHandler.END
        context.user_data["steam_sync_pending"] = True
        await query.edit_message_text(t("steam_import_mode_sync", lang))
        await context.bot.send_message(
            reply_chat_id(update),
            t("steam_import_sync_days_prompt", lang),
            reply_markup=_cancel_kb(lang),
        )
        return _wz()["STEAM_LIB_SYNC_DAYS"]

    # once
    twitch: TwitchClient = context.application.bot_data["twitch"]
    await query.edit_message_text(t("steam_import_running", lang))
    async with request_progress(context.bot, reply_chat_id(update), lang):
        stats = await import_steam_library_alerts(
            context.bot,
            db,
            user_id,
            lang,
            steam_id,
            kind=kind,
            enabled=False,
            twitch=twitch,
        )
    text = _format_import_result(lang, kind, stats)
    await context.bot.send_message(
        reply_chat_id(update),
        text,
        reply_markup=_menu(lang, user_id),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    analytics.capture(
        user_id,
        "steam_import_done",
        {
            "kind": kind,
            "mode": "once",
            **{k: v for k, v in stats.items() if isinstance(v, int)},
        },
    )
    context.user_data.clear()
    return ConversationHandler.END


async def receive_steam_sync_days(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user = update.effective_user
    if not user or not update.effective_message:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    raw = (update.effective_message.text or "").strip()
    if not raw.isdigit() or not (_SYNC_PERIOD_MIN <= int(raw) <= _SYNC_PERIOD_MAX):
        await update.effective_message.reply_text(
            t("steam_import_sync_days_invalid", lang),
            reply_markup=_cancel_kb(lang),
        )
        return _wz()["STEAM_LIB_SYNC_DAYS"]
    days = int(raw)
    steam_id = str(context.user_data.get("steam_id") or "")
    kind: SteamImportKind = context.user_data.get("steam_import_kind") or "release"
    if not steam_id:
        await update.effective_message.reply_text(t("steam_import_failed", lang))
        context.user_data.clear()
        return ConversationHandler.END
    now = datetime.now(timezone.utc)
    next_at = _next_sync_iso(days, from_dt=now)
    db.upsert_steam_sync(
        owner_id=user.id,
        steam_id=steam_id,
        period_days=days,
        next_sync_at=next_at,
        last_sync_at=now.isoformat(),
        sync_giveaways=True if kind == "giveaway" else None,
        sync_releases=True if kind == "release" else None,
    )
    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(context.application.job_queue, db)
    await update.effective_message.reply_text(
        t("steam_import_sync_enabled", lang, days=days),
    )
    twitch: TwitchClient = context.application.bot_data["twitch"]
    async with request_progress(context.bot, reply_chat_id(update), lang):
        stats = await import_steam_library_alerts(
            context.bot,
            db,
            user.id,
            lang,
            steam_id,
            kind=kind,
            enabled=True,
            twitch=twitch,
            prune_missing=True,
        )
    text = _format_import_result(lang, kind, stats)
    await update.effective_message.reply_text(
        text,
        reply_markup=_menu(lang, user.id),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    analytics.capture(
        user.id,
        "steam_import_done",
        {
            "kind": kind,
            "mode": "sync",
            "days": days,
            **{k: v for k, v in stats.items() if isinstance(v, int)},
        },
    )
    context.user_data.clear()
    return ConversationHandler.END


async def _sync_owner_steam_library(
    application: Any,
    row: SteamSync,
    *,
    advance_schedule: bool = True,
) -> dict[str, int] | None:
    db: Database = application.bot_data["db"]
    if not prem.has_feature_sync(db, row.owner_id, "twitch_sync"):
        logger.info(
            "Skipping Steam sync for owner %s: no twitch_sync feature", row.owner_id
        )
        return None
    if not row.sync_releases and not row.sync_giveaways:
        return None
    lang = _user_lang(db, row.owner_id)
    twitch: TwitchClient | None = application.bot_data.get("twitch")
    total: dict[str, int] = {}
    for kind in ("release", "giveaway"):
        if kind == "release" and not row.sync_releases:
            continue
        if kind == "giveaway" and not row.sync_giveaways:
            continue
        stats = await import_steam_library_alerts(
            application.bot,
            db,
            row.owner_id,
            lang,
            row.steam_id,
            kind=kind,  # type: ignore[arg-type]
            enabled=True,
            twitch=twitch,
            prune_missing=True,
        )
        for key, value in stats.items():
            if isinstance(value, int):
                total[key] = total.get(key, 0) + value
    if advance_schedule and row.period_days > 0:
        now = datetime.now(timezone.utc)
        db.touch_steam_sync(
            row.owner_id,
            last_sync_at=now.isoformat(),
            next_sync_at=_next_sync_iso(row.period_days, from_dt=now),
        )
    return total


async def sync_steam_libraries(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    now = datetime.now(timezone.utc).isoformat()
    due = db.get_due_steam_syncs(now)
    for row in due:
        try:
            await _sync_owner_steam_library(context.application, row)
        except Exception:
            logger.exception("Steam library sync failed owner=%s", row.owner_id)
