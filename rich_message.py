"""Bot API rich messages via PTB do_api_request (until PTB types land)."""
from __future__ import annotations

import logging
from typing import Any

from io import BytesIO

from telegram import InlineKeyboardMarkup, InputFile, Message
from telegram.error import BadRequest, TelegramError

logger = logging.getLogger(__name__)

# None = not probed; True/False after first success/unsupported failure.
_rich_ok: bool | None = None


def rich_messages_known_ok() -> bool | None:
    return _rich_ok


def _is_rich_unsupported_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    needles = (
        "unknown method",
        "method not found",
        "there is no method",
        "unsupported",
        "can't parse inputrichmessage",
        "can't parse rich",
    )
    return any(n in text for n in needles)


def _markup_dict(reply_markup: InlineKeyboardMarkup | None) -> dict | None:
    if reply_markup is None:
        return None
    return reply_markup.to_dict()


async def send_rich_message(
    bot,
    chat_id: int,
    rich_message: dict[str, Any],
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    message_thread_id: int | None = None,
    disable_notification: bool = False,
) -> Message | dict | None:
    """Send via sendRichMessage. Returns None if rich API is unavailable."""
    global _rich_ok
    if _rich_ok is False:
        return None
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": rich_message,
    }
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    if disable_notification:
        payload["disable_notification"] = True
    markup = _markup_dict(reply_markup)
    if markup is not None:
        payload["reply_markup"] = markup
    try:
        result = await bot.do_api_request(
            "sendRichMessage",
            api_kwargs=payload,
            return_type=Message,
        )
        # AsyncMock doubles look truthy and even int()-able — require a real shape.
        if isinstance(result, Message):
            mid = result.message_id
        elif isinstance(result, dict):
            mid = result.get("message_id")
        else:
            return None
        if mid is None or type(mid) is not int:
            return None
        _rich_ok = True
        return result
    except (BadRequest, TelegramError) as exc:
        if _is_rich_unsupported_error(exc):
            logger.info("sendRichMessage unavailable: %s", exc)
            _rich_ok = False
            return None
        raise


async def send_rich_message_draft(
    bot,
    *,
    chat_id: int,
    draft_id: int,
    rich_message: dict[str, Any],
    can_stop: bool = False,
    message_thread_id: int | None = None,
) -> bool:
    """Update a temporary rich draft (thinking). False if unavailable."""
    global _rich_ok
    if _rich_ok is False:
        return False
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "draft_id": draft_id,
        "can_stop": can_stop,
        "rich_message": rich_message,
    }
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    try:
        result = await bot.do_api_request(
            "sendRichMessageDraft",
            api_kwargs=payload,
        )
        if result is True or isinstance(result, (Message, dict)):
            _rich_ok = True
            return True
        # Some servers return empty/True-ish; treat explicit False as fail.
        if result is False or result is None:
            return False
        _rich_ok = True
        return True
    except (BadRequest, TelegramError) as exc:
        if _is_rich_unsupported_error(exc):
            logger.info("sendRichMessageDraft unavailable: %s", exc)
            _rich_ok = False
            return False
        raise


async def edit_rich_message(
    bot,
    *,
    chat_id: int,
    message_id: int,
    rich_message: dict[str, Any],
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Edit message as rich_message. False if rich edit unavailable."""
    global _rich_ok
    if _rich_ok is False:
        return False
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "rich_message": rich_message,
    }
    markup = _markup_dict(reply_markup)
    if markup is not None:
        payload["reply_markup"] = markup
    try:
        result = await bot.do_api_request("editMessageText", api_kwargs=payload)
        # Real API returns True or Message; reject AsyncMock doubles.
        if result is True or isinstance(result, Message):
            _rich_ok = True
            return True
        if isinstance(result, dict) and result.get("message_id") is not None:
            _rich_ok = True
            return True
        return False
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return True
        if _is_rich_unsupported_error(exc):
            logger.info("editMessageText(rich_message) unavailable: %s", exc)
            _rich_ok = False
            return False
        raise
    except TelegramError as exc:
        if _is_rich_unsupported_error(exc):
            _rich_ok = False
            return False
        raise


def build_alert_rich_message(
    text: str,
    *,
    image_position: str = "",
    image_file_id: str | None = None,
    photo_bytes: bytes | None = None,
    animation_bytes: bytes | None = None,
    video_bytes: bytes | None = None,
    skip_entity_detection: bool = False,
) -> dict[str, Any]:
    """Markdown rich_message for an alert, optionally with one cover/preview block."""
    body = text or ""
    media: list[dict[str, Any]] = []
    media_md = ""
    position = (image_position or "").strip()
    kind = ""
    payload_media: Any = None
    if video_bytes:
        kind = "video"
        payload_media = InputFile(BytesIO(video_bytes), filename="preview.mp4")
    elif animation_bytes:
        kind = "video"
        payload_media = InputFile(BytesIO(animation_bytes), filename="preview.mp4")
    elif photo_bytes:
        kind = "photo"
        payload_media = InputFile(BytesIO(photo_bytes), filename="cover.jpg")
    elif image_file_id:
        from twitch import is_custom_animation_image, telegram_media_file_id

        raw = str(image_file_id)
        if raw.startswith(("http://", "https://")):
            media_md = f"![]({raw})"
        elif is_custom_animation_image(raw):
            kind = "video"
            payload_media = telegram_media_file_id(raw)
        else:
            kind = "photo"
            payload_media = raw
    if kind and payload_media is not None:
        media_id = "cover"
        tg_kind = "video" if kind == "video" else "photo"
        media_md = f"![](tg://{tg_kind}?id={media_id})"
        media.append(
            {
                "id": media_id,
                "media": {"type": kind, "media": payload_media},
            }
        )
    if media_md:
        if position == "after":
            body = f"{body}\n\n{media_md}" if body else media_md
        else:
            body = f"{media_md}\n\n{body}" if body else media_md
    rich: dict[str, Any] = {"markdown": body}
    if media:
        rich["media"] = media
    if skip_entity_detection:
        rich["skip_entity_detection"] = True
    return rich


async def send_alert_rich_message(
    bot,
    *,
    chat_id: int,
    text: str,
    thread_id: int | None = None,
    image_file_id: str | None = None,
    image_position: str = "",
    photo_bytes: bytes | None = None,
    animation_bytes: bytes | None = None,
    video_bytes: bytes | None = None,
    disable_notification: bool = False,
    disable_link_preview: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | dict | None:
    rich = build_alert_rich_message(
        text,
        image_position=image_position,
        image_file_id=image_file_id,
        photo_bytes=photo_bytes,
        animation_bytes=animation_bytes,
        video_bytes=video_bytes,
        skip_entity_detection=disable_link_preview,
    )
    return await send_rich_message(
        bot,
        chat_id,
        rich,
        reply_markup=reply_markup,
        message_thread_id=thread_id,
        disable_notification=disable_notification,
    )


def reset_rich_support_for_tests() -> None:
    global _rich_ok
    _rich_ok = None
