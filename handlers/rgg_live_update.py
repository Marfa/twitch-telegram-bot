"""Refresh Telegram live-alert text when {rgg_*} placeholders change.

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

from db import Database
from db.models import Subscription
import rgg_land as rgg
from twitch import TwitchClient, template_uses_html

logger = logging.getLogger(__name__)

# bot_data key: sub_id → last edited HTML/text (skip edit when unchanged)
_RGG_TEXT_CACHE = "rgg_live_edit_text"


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
            template = sub.message_template or ""
            if not rgg.template_has_rgg_placeholder(template):
                continue
            title = str(stream.get("title") or "")
            if not rgg.stream_title_mentions_rgg(title):
                continue
            sub = prem.subscription_for_delivery(db, sub)
            out.append((sub, stream))
    return out


async def check_rgg_live_updates(context) -> None:
    """JobQueue: re-render + editMessage* when RGG fields change."""
    started = time.monotonic()
    bot_data = context.application.bot_data
    db: Database = bot_data["db"]
    twitch: TwitchClient = bot_data["twitch"]
    from handlers.stream_preview import live_streams_from_poll_snapshot

    live_streams = live_streams_from_poll_snapshot(bot_data)
    if not live_streams:
        return
    pairs = rgg_active_subscriptions(db, live_streams)
    if not pairs:
        return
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
    elapsed = time.monotonic() - started
    if edited or elapsed >= 5.0:
        logger.info(
            "RGG live update edited=%s candidates=%s took %.1fs",
            edited,
            len(pairs),
            elapsed,
        )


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
    parse_mode = ParseMode.HTML if template_uses_html(sub.message_template or "") else None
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
