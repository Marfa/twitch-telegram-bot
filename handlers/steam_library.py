"""Import Steam library via GaugeDB → giveaway_watch / release_watch alerts."""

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
)
from handlers.giveaway_watch import (
    canonicalize_igdb_platform_name,
    create_giveaway_watch_subscription,
    giveaways_feature_available,
)
from handlers.release_watch import (
    create_release_subscription,
    game_has_upcoming_release,
    load_game_release_dates,
)
from i18n import DEFAULT_LOCALE, btn, gaugedb_attribution, igdb_attribution, t
from request_progress import request_progress
from twitch import TwitchClient

logger = logging.getLogger(__name__)

SteamImportKind = Literal["giveaway", "release"]

_SYNC_PERIOD_MIN = 1
_SYNC_PERIOD_MAX = 30
_DEFAULT_DAYS_BEFORE = 1
_DEFAULT_DEAL_CUT_MIN = 1  # any Steam discount ≥1% (+ free offers still match)
_MAX_LIBRARY_GAMES = 2000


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


def _steam_pc_platform_prefs(db: Database, game_id: int) -> list[GiveawayPlatformPref]:
    out: list[GiveawayPlatformPref] = []
    for p in db.igdb_platforms_for_game(game_id):
        name = str(p.get("platform_name") or "")
        if "pc" not in canonicalize_igdb_platform_name(name):
            continue
        try:
            pid = int(p["platform_id"])
        except (TypeError, ValueError, KeyError):
            continue
        out.append(GiveawayPlatformPref(platform_id=pid, platform_name=name or "PC"))
    return out


def _steam_release_platform_prefs(
    all_dates: list[dict[str, Any]],
    *,
    now: int,
) -> tuple[list[ReleasePlatformPref], bool]:
    """Pick future Steam/PC dates; else date_unknown."""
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
        if "pc" not in canonicalize_igdb_platform_name(name) and "steam" not in name.casefold():
            # Keep non-PC future dates only if nothing PC-like exists later
            continue
        future.append(
            ReleasePlatformPref(
                platform_id=pid,
                platform_name=name or f"#{pid}",
                date=date_ts,
                human=str(row.get("human") or ""),
            )
        )
    if future:
        return future, False
    # No PC future rows — any future platform, else unknown
    for row in all_dates:
        try:
            date_ts = int(row["date"])
            pid = int(row["platform_id"])
        except (TypeError, ValueError, KeyError):
            continue
        if date_ts <= now:
            continue
        name = str(row.get("platform_name") or "")
        future.append(
            ReleasePlatformPref(
                platform_id=pid,
                platform_name=name or f"#{pid}",
                date=date_ts,
                human=str(row.get("human") or ""),
            )
        )
    if future:
        return future, False
    return [], True


async def classify_library_games(
    db: Database,
    twitch: TwitchClient | None,
    steam_games: list[dict[str, Any]],
    *,
    want_giveaways: bool,
    want_releases: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Map Steam apps → IGDB and split released / upcoming.

    Returns (giveaway_candidates, release_candidates, unmapped_count).
    Each candidate: {igdb_game_id, game_name, steam_app_id, …}.
    """
    giveaways: list[dict[str, Any]] = []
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
        upcoming = game_has_upcoming_release(game, dates, now=now)
        item = {
            "igdb_game_id": gid,
            "game_name": name,
            "steam_app_id": app_id,
            "dates": dates,
            "game": game,
        }
        if upcoming and want_releases:
            releases.append(item)
        elif (not upcoming) and want_giveaways:
            giveaways.append(item)
    return giveaways, releases, unmapped


async def import_steam_library_alerts(
    bot: Any,
    db: Database,
    user_id: int,
    lang: str,
    steam_id: str,
    *,
    want_giveaways: bool,
    want_releases: bool,
    enabled: bool = False,
    twitch: TwitchClient | None = None,
) -> dict[str, Any]:
    """Fetch library and create matching watches. Returns counters."""
    stats: dict[str, Any] = {
        "library": 0,
        "giveaway_imported": 0,
        "giveaway_skipped": 0,
        "release_imported": 0,
        "release_skipped": 0,
        "limited": 0,
        "unmapped": 0,
        "status_ok": 0,
        "library_status": "",
    }
    if not gaugedb.api_configured():
        stats["library_status"] = "unavailable"
        return stats
    country = gaugedb.default_country(lang=lang)
    status, games = await asyncio.to_thread(
        gaugedb.iter_player_games,
        steam_id,
        country=country,
        max_games=_MAX_LIBRARY_GAMES,
    )
    if status != "ready" and status != "partial":
        stats["library_status"] = status
        return stats
    stats["status_ok"] = 1
    stats["library_status"] = status
    stats["library"] = len(games)
    if want_giveaways and not giveaways_feature_available(db, user_id):
        want_giveaways = False
    giveaways, releases, unmapped = await classify_library_games(
        db,
        twitch,
        games,
        want_giveaways=want_giveaways,
        want_releases=want_releases,
    )
    stats["unmapped"] = unmapped
    owned = len(db.get_subscriptions_by_owner(user_id))
    remaining = max(0, MAX_SUBSCRIPTIONS_PER_OWNER - owned)

    async def _maybe_enable(login: str) -> bool:
        if not enabled:
            return False
        return await prem.may_enable_subscription_async(
            bot, db, user_id, twitch_username=login
        )

    for item in giveaways:
        if remaining <= 0:
            stats["limited"] += 1
            continue
        platforms = _steam_pc_platform_prefs(db, item["igdb_game_id"])
        prefs = GiveawayWatchPrefs(
            igdb_game_id=int(item["igdb_game_id"]),
            game_name=str(item["game_name"]),
            platforms=platforms,
            deal_cut_min=_DEFAULT_DEAL_CUT_MIN,
        )
        # create_* sets enabled via may_enable; we want paused for one-shot
        # unless sync path — temporarily patch by calling and then disabling
        sub, status = await create_giveaway_watch_subscription(
            bot, db, user_id, lang, prefs=prefs, allow_duplicate=False
        )
        if status == "giveaway_watch_already_subscribed":
            stats["giveaway_skipped"] += 1
            continue
        if status in ("sub_limit", "giveaways_beta_required", "giveaway_watch_create_failed"):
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

    for item in releases:
        if remaining <= 0:
            stats["limited"] += 1
            continue
        plats, date_unknown = _steam_release_platform_prefs(
            item.get("dates") or [], now=int(time.time())
        )
        prefs = ReleaseWatchPrefs(
            igdb_game_id=int(item["igdb_game_id"]),
            game_name=str(item["game_name"]),
            days_before=_DEFAULT_DAYS_BEFORE,
            platforms=plats,
            date_unknown=date_unknown,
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

    return stats


def _format_import_result(lang: str, kind: SteamImportKind, stats: dict[str, Any]) -> str:
    if not stats.get("status_ok"):
        status = str(stats.get("library_status") or "unavailable")
        key = {
            "private": "steam_import_private",
            "rate_limited": "steam_import_rate_limited",
        }.get(status, "steam_import_failed")
        return t(key, lang)
    lines = [
        t(
            "steam_import_done",
            lang,
            library=stats.get("library", 0),
            unmapped=stats.get("unmapped", 0),
        )
    ]
    if kind == "giveaway" or stats.get("giveaway_imported") or stats.get("giveaway_skipped"):
        lines.append(
            t(
                "steam_import_giveaway_stats",
                lang,
                imported=stats.get("giveaway_imported", 0),
                skipped=stats.get("giveaway_skipped", 0),
            )
        )
    if kind == "release" or stats.get("release_imported") or stats.get("release_skipped"):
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
    lines.append(igdb_attribution(lang))
    lines.append(gaugedb_attribution(lang))
    return "\n".join(lines)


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
    prompt = t("steam_import_prompt", lang) + hint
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
    raw = (update.effective_message.text or "").strip()
    kind: SteamImportKind = context.user_data.get("steam_import_kind") or "giveaway"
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
        # Preview counts (cheap enough for a few hundred mapped games)
        country = gaugedb.default_country(lang=lang)
        lib_status, games = await asyncio.to_thread(
            gaugedb.iter_player_games,
            steam_id,
            country=country,
            max_games=_MAX_LIBRARY_GAMES,
        )
        if lib_status not in ("ready", "partial"):
            key = {
                "private": "steam_import_private",
                "rate_limited": "steam_import_rate_limited",
            }.get(lib_status, "steam_import_failed")
            await update.effective_message.reply_text(
                t(key, lang),
                reply_markup=_cancel_kb(lang),
            )
            return _wz()["STEAM_LIB_ID"]
        twitch: TwitchClient = context.application.bot_data["twitch"]
        want_g = kind == "giveaway"
        want_r = kind == "release"
        giveaways, releases, unmapped = await classify_library_games(
            db,
            twitch,
            games,
            want_giveaways=want_g,
            want_releases=want_r,
        )
    context.user_data["steam_id"] = steam_id
    context.user_data["steam_preview"] = {
        "library": len(games),
        "giveaways": len(giveaways),
        "releases": len(releases),
        "unmapped": unmapped,
    }
    name = ""
    if isinstance(profile, dict):
        p = profile.get("profile") if isinstance(profile.get("profile"), dict) else {}
        name = str(p.get("name") or "")
    preview = t(
        "steam_import_preview",
        lang,
        steam_id=steam_id,
        name=name or "—",
        library=len(games),
        matches=len(giveaways) if kind == "giveaway" else len(releases),
        unmapped=unmapped,
        kind_label=(
            t("steam_import_kind_giveaway", lang)
            if kind == "giveaway"
            else t("steam_import_kind_release", lang)
        ),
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
    kind: SteamImportKind = context.user_data.get("steam_import_kind") or "giveaway"
    if not steam_id:
        await query.edit_message_text(t("steam_import_failed", lang))
        context.user_data.clear()
        return ConversationHandler.END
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
            t("import_sync_days_prompt", lang),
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
            want_giveaways=(kind == "giveaway"),
            want_releases=(kind == "release"),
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
        {"kind": kind, "mode": "once", **{k: v for k, v in stats.items() if isinstance(v, int)}},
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
            t("import_sync_days_invalid", lang),
            reply_markup=_cancel_kb(lang),
        )
        return _wz()["STEAM_LIB_SYNC_DAYS"]
    days = int(raw)
    steam_id = str(context.user_data.get("steam_id") or "")
    kind: SteamImportKind = context.user_data.get("steam_import_kind") or "giveaway"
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
            want_giveaways=(kind == "giveaway"),
            want_releases=(kind == "release"),
            enabled=True,
            twitch=twitch,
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
        {"kind": kind, "mode": "sync", "days": days, **{k: v for k, v in stats.items() if isinstance(v, int)}},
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
    lang = _user_lang(db, row.owner_id)
    twitch: TwitchClient | None = application.bot_data.get("twitch")
    stats = await import_steam_library_alerts(
        application.bot,
        db,
        row.owner_id,
        lang,
        row.steam_id,
        want_giveaways=bool(row.sync_giveaways),
        want_releases=bool(row.sync_releases),
        enabled=True,
        twitch=twitch,
    )
    if advance_schedule and row.period_days > 0:
        now = datetime.now(timezone.utc)
        db.touch_steam_sync(
            row.owner_id,
            last_sync_at=now.isoformat(),
            next_sync_at=_next_sync_iso(row.period_days, from_dt=now),
        )
    return stats


async def sync_steam_libraries(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    now = datetime.now(timezone.utc).isoformat()
    due = db.get_due_steam_syncs(now)
    for row in due:
        try:
            await _sync_owner_steam_library(context.application, row)
        except Exception:
            logger.exception("Steam library sync failed owner=%s", row.owner_id)
