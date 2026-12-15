"""Analytics for edits of posts in channels and groups.

Telegram reports an edited channel post as ``edited_channel_post``; it never
arrives in ``edited_message``. A handler that listens only to
``edited_message`` therefore sees no channel edits at all. This handler listens
to both update types and records one event with the editor, the chat and the
edit time.

A channel edit carries no ``from_user`` — the Bot API does not name the admin
who edited the post. For channel posts the event uses ``sender_chat`` and
leaves the editor fields empty.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import analytics
from telegram import Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

TRACKED_CHAT_TYPES = frozenset({"channel", "group", "supergroup"})


def _chat_type(chat: Any) -> str:
    value = getattr(chat, "type", "")
    return str(getattr(value, "value", value) or "")


def edited_post(update: Update) -> tuple[Any, bool]:
    """Return (message, is_channel_post) for either edit update, else (None, False)."""
    message = getattr(update, "edited_message", None)
    if message is not None:
        return message, False
    message = getattr(update, "edited_channel_post", None)
    if message is not None:
        return message, True
    return None, False


def _edit_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        when = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc).isoformat()
    return ""


def _editor_properties(message: Any) -> dict[str, Any]:
    editor = getattr(message, "from_user", None)
    sender_chat = getattr(message, "sender_chat", None)
    return {
        "editor_id": int(editor.id) if editor is not None and editor.id else None,
        "editor_username": getattr(editor, "username", None) if editor else None,
        "editor_is_bot": bool(getattr(editor, "is_bot", False)) if editor else None,
        "sender_chat_id": (
            int(sender_chat.id) if sender_chat is not None and sender_chat.id else None
        ),
    }


async def track_post_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record ``post_edited`` for an edited post in a channel or group."""
    message, is_channel_post = edited_post(update)
    chat = update.effective_chat
    if message is None or chat is None:
        return
    chat_type = _chat_type(chat)
    if chat_type not in TRACKED_CHAT_TYPES:
        return

    properties: dict[str, Any] = {
        "chat_id": int(chat.id),
        "chat_type": chat_type,
        "chat_title": getattr(chat, "title", None),
        "is_channel_post": is_channel_post,
        "message_id": int(message.message_id),
        "edit_date": _edit_timestamp(getattr(message, "edit_date", None)),
        **_editor_properties(message),
    }

    # Keep unknown editors off the user profile table: capture them as a system
    # event and carry the id in the properties instead.
    editor_id = properties.get("editor_id")
    known_editor = False
    db = context.application.bot_data.get("db")
    if editor_id is not None and db is not None:
        try:
            known_editor = bool(db.user_exists(int(editor_id)))
        except Exception:
            logger.exception("user_exists failed for editor %s", editor_id)
    properties["editor_known_user"] = known_editor

    analytics.capture(
        int(editor_id) if known_editor and editor_id is not None else None,
        "post_edited",
        properties,
    )
