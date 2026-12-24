"""Refresh Telegram live-alert text when {rgg_*} placeholders change.

Also fires category-change alerts when the streamer's current RGG game changes
(title has RGG/РГГ), unless Helix already reported a category change for that
broadcaster since the last RGG poll. Does not write stream_category_marks.

Reuses subscriptions.last_message_id (same as stream preview / delete_previous).
Telegram DM/channel/group only. Edit while the stream is still live.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut
from telegram.constants import ParseMode

from db import Database, is_category_watch_sub, is_on_notify_cooldown
from db.models import Subscription
import rgg_land as rgg
from twitch import TwitchClient, template_uses_html

logger = logging.getLogger(__name__)

# bot_data key: sub_id → last edited HTML/text (skip edit when unchanged)
_RGG_TEXT_CACHE = "rgg_live_edit_text"
# bot_data: twitch_user_id → last seen RGG current game (leaderboard)
_LAST_RGG_GAMES = "last_rgg_games"
_LAST_RGG_GAMES_PRIMED = "last_rgg_games_primed"
# bot_data: set of twitch_user_id that got a Helix category-change this poll window
HELIX_CATEGORY_CHANGED_UIDS = "helix_category_changed_uids"
_EMPTY_GAME = "—"


def _telegram_dest(sub: Subscription) -> bool:
    return str(getattr(sub, "dest_type", "") or "") in {
        "dm",
        "channel",
        "group",
        "chat",
    }


def rgg_active_subscriptions(
    db: Database, live_streams: dict[str, dict]
) -> list[tuple[Subscription, dict[str, Any]]]:
    """Enabled live subs with {rgg_*} whose broadcaster is currently live."""
    import premium as prem

    out: list[tuple[Subscription, dict[str, Any]]] = []
    for uid, stream in (live_streams or {}).items():
        uid_s = str(uid or "").strip()
        if not uid_s:
            continue
        for sub in db.get_enabled_by_twitch_user_id(uid_s):
            if not sub.notify_on_live:
                continue
            if not sub.last_message_id or not sub.chat_id:
                continue
            if not _telegram_dest(sub):
                continue
            from handlers.manual_alerts import active_manual_template

            template = active_manual_template(
                sub, str(stream.get("id") or "")
            ) or (sub.message_template or "")
            if not rgg.template_has_rgg_placeholder(template):
                continue
            title = str(stream.get("title") or "")
            if not rgg.stream_title_mentions_rgg(title):
                continue
            sub = prem.subscription_for_delivery(db, sub)
            out.append((sub, stream))
    return out


def rgg_game_change_events(
    last_rgg_games: dict[str, str],
    current_games: dict[str, str],
    *,
    primed: bool,
    helix_changed: set[str] | frozenset[str],
    live_uids: set[str],
    rgg_title_uids: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """Update last_rgg_games; return uids whose RGG game changed (Helix-deduped).

    Empty / «—» games are ignored (state not advanced). Offline uids and those
    whose title no longer mentions RGG/РГГ are dropped.
    When Helix already fired category-change for a uid, sync state but do not alert.
    """
    title_ok = (
        {str(u) for u in rgg_title_uids}
        if rgg_title_uids is not None
        else set(live_uids)
    )
    for uid in list(last_rgg_games):
        if uid not in live_uids or uid not in title_ok:
            last_rgg_games.pop(uid, None)
    changed: list[str] = []
    for uid, raw in (current_games or {}).items():
        uid_s = str(uid or "").strip()
        if not uid_s or uid_s not in live_uids:
            continue
        game = str(raw or "").strip()
        if not game or game == _EMPTY_GAME:
            continue
        prev = last_rgg_games.get(uid_s)
        if primed and prev is not None and game != prev:
            if uid_s not in helix_changed:
                changed.append(uid_s)
        last_rgg_games[uid_s] = game
    return changed


def _uids_wanting_category_via_rgg(
    db: Database, live_streams: dict[str, dict]
) -> list[str]:
    """Live broadcasters with RGG/РГГ in title and at least one category-change sub."""
    from handlers.notifications import _wants_category_change_alert

    out: list[str] = []
    for uid, stream in (live_streams or {}).items():
        uid_s = str(uid or "").strip()
        if not uid_s:
            continue
        title = str((stream or {}).get("title") or "")
        if not rgg.stream_title_mentions_rgg(title):
            continue
        wants = False
        for sub in db.get_enabled_by_twitch_user_id(uid_s):
            if is_category_watch_sub(sub):
                continue
            if _wants_category_change_alert(sub):
                wants = True
                break
        if wants:
            out.append(uid_s)
    return out


def _fetch_rgg_games_for_uids(
    live_streams: dict[str, dict], uids: list[str]
) -> dict[str, str]:
    """In-progress RGG game per uid (player page). Skip Helix real-game categories.

    Only when Helix is Just Chatting / Retro (or empty) and RGG has «В процессе».
    Completed-only / no in-progress → omit (Helix owns the category signal).
    """
    from twitch import helix_is_rgg_non_game_category

    games: dict[str, str] = {}
    for uid in uids:
        stream = live_streams.get(uid) or {}
        helix_id = str(stream.get("game_id") or "").strip()
        helix_name = str(stream.get("game_name") or "").strip()
        # Empty Helix category: treat like non-game (RGG may fill the gap).
        if helix_id or helix_name:
            if not helix_is_rgg_non_game_category(helix_id, helix_name):
                continue
        login = str(
            stream.get("user_login") or stream.get("user_name") or ""
        ).strip()
        if not login:
            continue
        try:
            snap = rgg.get_player_snapshot(login, need_turn_cell=True)
            if not snap.in_progress:
                continue
            game = str(snap.game or "").strip()
            if game and game != "—":
                games[uid] = game
        except Exception:
            logger.warning(
                "RGG game snapshot failed uid=%s login=%s",
                uid,
                login[:32],
                exc_info=True,
            )
    return games


async def check_rgg_live_updates(context) -> None:
    """JobQueue: re-render + editMessage* when RGG fields change; category via RGG."""
    started = time.monotonic()
    bot_data = context.application.bot_data
    db: Database = bot_data["db"]
    twitch: TwitchClient = bot_data["twitch"]
    from handlers.stream_preview import live_streams_from_poll_snapshot

    live_streams = live_streams_from_poll_snapshot(bot_data)
    if not live_streams:
        # Still drop Helix suppress marks so they do not stick forever.
        bot_data.pop(HELIX_CATEGORY_CHANGED_UIDS, None)
        return
    pairs = rgg_active_subscriptions(db, live_streams)
    edited = 0
    for sub, stream in pairs:
        try:
            ok = await refresh_rgg_alert_message(
                context.bot,
                db,
                twitch,
                sub,
                stream,
                bot_data=bot_data,
            )
            if ok:
                edited += 1
        except Exception:
            logger.warning(
                "RGG live update failed sub=%s",
                getattr(sub, "id", None),
                exc_info=True,
            )
        await asyncio.sleep(0.05)

    cat_sent = 0
    try:
        cat_sent = await _notify_rgg_category_changes(
            context, db, twitch, live_streams, bot_data=bot_data
        )
    except Exception:
        logger.warning("RGG category-change pass failed", exc_info=True)
        bot_data.pop(HELIX_CATEGORY_CHANGED_UIDS, None)

    elapsed = time.monotonic() - started
    if edited or cat_sent or elapsed >= 5.0:
        logger.info(
            "RGG live update edited=%s cat=%s edit_candidates=%s took %.1fs",
            edited,
            cat_sent,
            len(pairs),
            elapsed,
        )


async def _notify_rgg_category_changes(
    context,
    db: Database,
    twitch: TwitchClient,
    live_streams: dict[str, dict],
    *,
    bot_data: dict[str, Any],
) -> int:
    """Send category alerts when RGG current game changes (Helix-deduped)."""
    from handlers.alert_history import _vod_offset_seconds
    from handlers.delivery import _send_notification
    from handlers.notifications import (
        ALERT_JOB_CATEGORY,
        _send_delayed_category_notification,
        _should_skip_category_filter,
        _should_skip_ignored_alert,
        _sub_for_delivery,
        _wants_category_change_alert,
        schedule_alert_run_once,
    )
    from handlers.wizard import _render_sub_template

    last_rgg: dict[str, str] = bot_data.setdefault(_LAST_RGG_GAMES, {})
    primed = bool(bot_data.get(_LAST_RGG_GAMES_PRIMED))
    helix_raw = bot_data.get(HELIX_CATEGORY_CHANGED_UIDS) or set()
    helix_changed = {str(u) for u in helix_raw} if helix_raw else set()

    candidate_uids = _uids_wanting_category_via_rgg(db, live_streams)
    live_uids = {str(u) for u in live_streams}
    rgg_title_uids = {
        str(uid)
        for uid, stream in live_streams.items()
        if rgg.stream_title_mentions_rgg(str((stream or {}).get("title") or ""))
    }
    current: dict[str, str] = {}
    if candidate_uids:
        current = await asyncio.to_thread(
            _fetch_rgg_games_for_uids, live_streams, candidate_uids
        )
    # Always run the state machine so offline / non-RGG uids are pruned.
    changed = rgg_game_change_events(
        last_rgg,
        current,
        primed=primed,
        helix_changed=helix_changed,
        live_uids=live_uids,
        rgg_title_uids=rgg_title_uids,
    )
    bot_data[_LAST_RGG_GAMES_PRIMED] = True
    # Suppress window ends after this RGG tick (Helix edge already consumed or stale).
    bot_data.pop(HELIX_CATEGORY_CHANGED_UIDS, None)

    if not changed:
        return 0

    sent = 0
    jq = getattr(context, "job_queue", None) or getattr(
        context.application, "job_queue", None
    )
    for uid in changed:
        stream = live_streams.get(uid) or {}
        username = stream.get("user_login", stream.get("user_name", ""))
        game = stream.get("game_name", "")
        title = stream.get("title", "")
        stream_id = str(stream.get("id") or "")
        for sub in db.get_enabled_by_twitch_user_id(uid):
            sub = _sub_for_delivery(db, sub)
            if is_category_watch_sub(sub):
                continue
            if not _wants_category_change_alert(sub):
                continue
            if is_on_notify_cooldown(sub):
                continue
            if await _should_skip_ignored_alert(
                sub, db, twitch, game, title, stream.get("game_id")
            ):
                continue
            if _should_skip_category_filter(sub, stream.get("game_id")):
                continue
            if sub.delay_minutes > 0:
                game_id = str(stream.get("game_id") or "") or f"rgg:{uid}"
                schedule_alert_run_once(
                    jq,
                    _send_delayed_category_notification,
                    when=sub.delay_minutes * 60,
                    data={
                        "sub_id": sub.id,
                        "stream_id": stream_id,
                        "vod_offset_seconds": _vod_offset_seconds(stream),
                    },
                    name=f"delay_cat_{sub.id}_{game_id}",
                    replace_existing=True,
                    db=db,
                    kind=ALERT_JOB_CATEGORY,
                )
                sent += 1
                continue
            text = _render_sub_template(
                sub, username, game, title, twitch=twitch, stream=stream
            )
            await _send_notification(
                context.bot,
                db,
                sub,
                text,
                alert_type="category",
                stream=stream,
                stream_id=stream_id,
                vod_offset_seconds=_vod_offset_seconds(stream),
                twitch=twitch,
                bot_data=bot_data,
            )
            sent += 1
            await asyncio.sleep(0.05)
    if sent:
        logger.info(
            "RGG category-change alerts sent=%s uids=%s",
            sent,
            ",".join(changed[:12]),
        )
    return sent


async def refresh_rgg_alert_message(
    bot,
    db: Database,
    twitch: TwitchClient,
    sub: Subscription,
    stream: dict[str, Any],
    *,
    bot_data: dict[str, Any] | None = None,
) -> bool:
    mid = sub.last_message_id
    if not mid or not sub.chat_id:
        return False
    from handlers.wizard import _render_sub_template

    login = str(
        stream.get("user_login")
        or getattr(sub, "twitch_username", "")
        or ""
    ).strip()
    game = str(stream.get("game_name") or "")
    title = str(stream.get("title") or "")
    text = _render_sub_template(
        sub,
        login,
        game,
        title,
        twitch=twitch,
        stream=stream,
    )
    cache = (bot_data or {}).setdefault(_RGG_TEXT_CACHE, {})
    prev = cache.get(int(sub.id))
    if prev == text:
        return False
    from handlers.manual_alerts import active_manual_template

    caption_template = active_manual_template(
        sub, str(stream.get("id") or "")
    ) or (sub.message_template or "")
    parse_mode = ParseMode.HTML if template_uses_html(caption_template) else None
    has_media = bool(getattr(sub, "image_file_id", None))
    try:
        if has_media:
            kwargs: dict[str, Any] = {
                "chat_id": int(sub.chat_id),
                "message_id": int(mid),
                "caption": text,
            }
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            try:
                await bot.edit_message_caption(**kwargs)
            except BadRequest as exc:
                err = str(exc).lower()
                if parse_mode and ("parse" in err or "entity" in err or "tag" in err):
                    kwargs.pop("parse_mode", None)
                    await bot.edit_message_caption(**kwargs)
                elif "message is not modified" in err:
                    cache[int(sub.id)] = text
                    return False
                else:
                    raise
        else:
            kwargs = {
                "chat_id": int(sub.chat_id),
                "message_id": int(mid),
                "text": text,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            try:
                await bot.edit_message_text(**kwargs)
            except BadRequest as exc:
                err = str(exc).lower()
                if parse_mode and ("parse" in err or "entity" in err or "tag" in err):
                    kwargs.pop("parse_mode", None)
                    await bot.edit_message_text(**kwargs)
                elif "message is not modified" in err:
                    cache[int(sub.id)] = text
                    return False
                else:
                    raise
        cache[int(sub.id)] = text
        logger.info(
            "RGG live alert edited sub=%s chat=%s mid=%s",
            sub.id,
            sub.chat_id,
            mid,
        )
        return True
    except RetryAfter as exc:
        await asyncio.sleep(float(exc.retry_after) + 0.5)
        return False
    except TimedOut:
        logger.info("RGG live edit timed out sub=%s", sub.id)
        return False
    except (BadRequest, Forbidden) as exc:
        err = str(exc).lower()
        if "message to edit not found" in err or "message can't be edited" in err:
            cache.pop(int(sub.id), None)
            logger.info(
                "RGG live edit skipped sub=%s reason=%s",
                sub.id,
                err[:80],
            )
            return False
        logger.warning(
            "RGG live edit failed sub=%s err=%s",
            sub.id,
            exc,
        )
        return False
