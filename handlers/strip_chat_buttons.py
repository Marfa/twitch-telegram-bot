"""One-shot: drop the removed stream-chat button from already sent alerts."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

from telegram.error import BadRequest, Forbidden, RetryAfter

logger = logging.getLogger(__name__)

_TELEGRAM_DESTS = frozenset({"dm", "channel", "group"})


async def strip_removed_chat_buttons(bot: Any, db: Any) -> None:
    """Rebuild remaining alert buttons for subscriptions that still have the flag."""
    from handlers.delivery import _alert_chat_button_markup, _cached_bot_username

    subs = db.list_subscriptions_with_chat_button()
    if not subs:
        return
    bot_username = await _cached_bot_username(bot, None)
    edited = 0
    for sub in subs:
        from i18n import DEFAULT_LOCALE

        lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
        clean = replace(sub, attach_chat_button=False)
        markup = _alert_chat_button_markup(
            clean, lang, db=db, bot_username=bot_username
        )
        targets: set[tuple[int, int]] = set()
        if (
            sub.dest_type in _TELEGRAM_DESTS
            and sub.chat_id
            and getattr(sub, "last_message_id", None)
        ):
            targets.add((int(sub.chat_id), int(sub.last_message_id)))
        for row in db.list_alert_delivery_log_for_subscription(sub.id):
            if row.dest_type not in _TELEGRAM_DESTS:
                continue
            if row.chat_id and row.message_id:
                targets.add((int(row.chat_id), int(row.message_id)))
        for chat_id, message_id in targets:
            if await _edit_markup(bot, chat_id, message_id, markup):
                edited += 1
            await asyncio.sleep(0.05)
    cleared = db.disable_all_chat_buttons()
    logger.info(
        "stripped stream-chat buttons from alerts edited=%s subs=%s",
        edited,
        cleared,
    )


async def _edit_markup(bot: Any, chat_id: int, message_id: int, markup: Any) -> bool:
    for attempt in range(3):
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
            )
            return True
        except RetryAfter as exc:
            await asyncio.sleep(float(getattr(exc, "retry_after", 1) or 1))
        except BadRequest as exc:
            text = str(exc).lower()
            if "not modified" in text or "message to edit not found" in text:
                return False
            logger.debug(
                "chat-button strip skipped chat=%s msg=%s: %s",
                chat_id,
                message_id,
                exc,
            )
            return False
        except Forbidden:
            return False
        except Exception:
            if attempt + 1 >= 3:
                logger.exception(
                    "chat-button strip failed chat=%s msg=%s", chat_id, message_id
                )
                return False
            await asyncio.sleep(0.4 * (attempt + 1))
    return False
