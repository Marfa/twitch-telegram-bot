"""Rewrite the live-start alert in place when a stream-end alert asks for it."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from telegram.error import BadRequest, Forbidden, RetryAfter

from db import Database, Subscription
from twitch import (
    is_custom_animation_image,
    is_dynamic_alert_image,
    is_stream_file_video_preview_image,
    is_stream_video_preview_image,
)

logger = logging.getLogger(__name__)

_TELEGRAM_DESTS = frozenset({"dm", "chat", "channel", "group"})


def send_media_kind(
    *,
    image_file_id: str | None,
    photo_bytes: bytes | None,
    animation_bytes: bytes | None,
    video_bytes: bytes | None,
    image_photo: str | None,
) -> str:
    if video_bytes:
        return "video"
    if animation_bytes:
        return "animation"
    if photo_bytes or image_photo:
        if is_stream_file_video_preview_image(image_file_id):
            return "video"
        if is_stream_video_preview_image(image_file_id) or is_custom_animation_image(
            image_file_id
        ):
            return "animation"
        return "photo"
    if image_file_id and not photo_bytes and not image_photo:
        # Cover configured but this send has no resolved media → text-only.
        return "text"
    return "text"


def live_alert_media_kind(live: Subscription) -> str:
    fid = getattr(live, "image_file_id", None)
    if getattr(live, "last_companion_message_id", None):
        # Companion carries the cover; primary may be text or media.
        if is_dynamic_alert_image(fid):
            return send_media_kind(
                image_file_id=fid,
                photo_bytes=None,
                animation_bytes=None,
                video_bytes=None,
                image_photo=fid,
            )
        if fid:
            return send_media_kind(
                image_file_id=fid,
                photo_bytes=None,
                animation_bytes=None,
                video_bytes=None,
                image_photo=fid,
            )
        return "photo"
    if not fid:
        return "text"
    return send_media_kind(
        image_file_id=fid,
        photo_bytes=None,
        animation_bytes=None,
        video_bytes=None,
        image_photo=fid,
    )


def _same_dest(a: Subscription, b: Subscription) -> bool:
    return (
        a.owner_id == b.owner_id
        and str(a.twitch_user_id or "") == str(b.twitch_user_id or "")
        and str(a.dest_type or "") == str(b.dest_type or "")
        and int(a.chat_id or 0) == int(b.chat_id or 0)
        and (a.thread_id or None) == (b.thread_id or None)
    )


def _recorded_live_stream_id(db: Database, live: Subscription) -> str:
    dest = str(live.dest_type or "")
    if dest == "dm":
        try:
            rows = db.list_alert_history(live.owner_id, limit=80)
        except Exception:
            return ""
        for row in rows:
            if int(getattr(row, "subscription_id", 0) or 0) != int(live.id):
                continue
            if str(getattr(row, "alert_type", "") or "") != "live":
                continue
            return str(getattr(row, "stream_id", "") or "").strip()
        return ""
    try:
        rows = db.list_alert_delivery_log_for_subscription(live.id)
    except Exception:
        return ""
    for row in reversed(rows):
        if str(getattr(row, "alert_type", "") or "") != "live":
            continue
        return str(getattr(row, "stream_id", "") or "").strip()
    return ""


def find_live_alert_for_end_edit(
    db: Database, end_sub: Subscription, stream_id: str
) -> Subscription | None:
    """Live sibling whose last message belongs to this stream, same destination."""
    if str(end_sub.dest_type or "") not in _TELEGRAM_DESTS:
        return None
    want_sid = str(stream_id or "").strip()
    try:
        siblings = db.get_subscriptions_by_owner(end_sub.owner_id)
    except Exception:
        return None
    for live in siblings:
        if int(live.id) == int(end_sub.id):
            continue
        if not bool(getattr(live, "notify_on_live", False)):
            continue
        if not _same_dest(live, end_sub):
            continue
        if not getattr(live, "last_message_id", None):
            continue
        recorded = _recorded_live_stream_id(db, live)
        if want_sid and recorded and recorded != want_sid:
            continue
        return live
    return None


def live_alert_message_ids(live: Subscription) -> set[int]:
    ids: set[int] = set()
    mid = getattr(live, "last_message_id", None)
    if mid:
        ids.add(int(mid))
    companion = getattr(live, "last_companion_message_id", None)
    if companion:
        ids.add(int(companion))
    return ids


def _edit_targets(live: Subscription) -> tuple[int | None, int | None]:
    """Return (text_or_caption_id, media_id)."""
    primary = getattr(live, "last_message_id", None)
    companion = getattr(live, "last_companion_message_id", None)
    if not primary:
        return None, None
    primary_i = int(primary)
    companion_i = int(companion) if companion else None
    prefer_media = is_dynamic_alert_image(getattr(live, "image_file_id", None))
    has_cover = bool(getattr(live, "image_file_id", None) or companion_i)
    if companion_i:
        if prefer_media:
            return companion_i, primary_i
        return primary_i, companion_i
    if has_cover:
        return primary_i, primary_i
    return primary_i, None


async def _edit_text_or_caption(
    bot,
    *,
    chat_id: int,
    message_id: int,
    text: str,
    parse_mode: str | None,
    reply_markup,
    disable_preview: bool,
) -> bool:
    kwargs: dict[str, Any] = {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "reply_markup": reply_markup,
    }
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    from rich_template import template_uses_rich_markdown

    if template_uses_rich_markdown(text):
        from rich_message import edit_rich_message

        edited = await edit_rich_message(
            bot,
            chat_id=int(chat_id),
            message_id=int(message_id),
            rich_message={"markdown": text},
            reply_markup=reply_markup,
        )
        if edited:
            return True
    try:
        await bot.edit_message_text(
            text,
            disable_web_page_preview=disable_preview,
            **kwargs,
        )
        return True
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=int(chat_id),
                    message_id=int(message_id),
                    reply_markup=reply_markup,
                )
            except BadRequest:
                pass
            return True
        caption_tokens = (
            "there is no text",
            "message can't be edited",
            "message to edit has no text",
            "no text in the message",
        )
        if any(token in err for token in caption_tokens):
            try:
                await bot.edit_message_caption(caption=text, **kwargs)
                return True
            except BadRequest as cap_exc:
                cap_err = str(cap_exc).lower()
                if "message is not modified" in cap_err:
                    return True
                logger.warning(
                    "end-edit caption failed chat=%s mid=%s: %s",
                    chat_id,
                    message_id,
                    cap_exc,
                )
                return False
        if any(
            token in err
            for token in (
                "message to edit not found",
                "message not found",
                "message identifier is not specified",
            )
        ):
            return False
        logger.warning(
            "end-edit text failed chat=%s mid=%s: %s", chat_id, message_id, exc
        )
        return False
    except Forbidden:
        raise
    except RetryAfter:
        raise


async def _try_replace_media(
    bot,
    *,
    chat_id: int,
    message_id: int,
    text: str,
    parse_mode: str | None,
    reply_markup,
    image_file_id: str | None,
    image_photo: str | None,
    photo_bytes: bytes | None,
    animation_bytes: bytes | None,
    video_bytes: bytes | None,
    end_kind: str,
) -> bool:
    from io import BytesIO

    from telegram import (
        InputFile,
        InputMediaAnimation,
        InputMediaPhoto,
        InputMediaVideo,
    )

    media = None
    caption_kwargs: dict[str, Any] = {"caption": text}
    if parse_mode:
        caption_kwargs["parse_mode"] = parse_mode
    try:
        if end_kind == "video" and video_bytes:
            media = InputMediaVideo(
                media=InputFile(BytesIO(video_bytes), filename="preview.mp4"),
                **caption_kwargs,
            )
        elif end_kind == "animation" and animation_bytes:
            media = InputMediaAnimation(
                media=InputFile(BytesIO(animation_bytes), filename="preview.mp4"),
                **caption_kwargs,
            )
        elif end_kind == "photo":
            if photo_bytes:
                media = InputMediaPhoto(
                    media=InputFile(BytesIO(photo_bytes), filename="cover.jpg"),
                    **caption_kwargs,
                )
            elif image_photo or image_file_id:
                media = InputMediaPhoto(
                    media=str(image_photo or image_file_id),
                    **caption_kwargs,
                )
        if media is None:
            return False
        await bot.edit_message_media(
            chat_id=int(chat_id),
            message_id=int(message_id),
            media=media,
            reply_markup=reply_markup,
        )
        return True
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return True
        logger.info(
            "end-edit media replace skipped chat=%s mid=%s: %s",
            chat_id,
            message_id,
            exc,
        )
        return False
    except Forbidden:
        raise
    except RetryAfter:
        raise


async def try_update_live_alert_for_end(
    bot,
    db: Database,
    live: Subscription,
    *,
    text: str,
    parse_mode: str | None,
    reply_markup,
    disable_preview: bool,
    end_kind: str,
    image_file_id: str | None,
    image_photo: str | None,
    photo_bytes: bytes | None,
    animation_bytes: bytes | None,
    video_bytes: bytes | None,
) -> Any | None:
    """Edit the live alert. Returns a message-like object, or None to send anew."""
    chat_id = getattr(live, "chat_id", None)
    if chat_id in (None, 0):
        return None
    text_id, media_id = _edit_targets(live)
    if not text_id:
        return None
    live_kind = live_alert_media_kind(live)
    kinds_match = live_kind == end_kind

    if media_id and not kinds_match and end_kind != "text":
        replaced = await _try_replace_media(
            bot,
            chat_id=int(chat_id),
            message_id=int(media_id),
            text=text if text_id == media_id else "",
            parse_mode=parse_mode,
            reply_markup=reply_markup if text_id == media_id else None,
            image_file_id=image_file_id,
            image_photo=image_photo,
            photo_bytes=photo_bytes,
            animation_bytes=animation_bytes,
            video_bytes=video_bytes,
            end_kind=end_kind,
        )
        if replaced and text_id == media_id:
            return SimpleNamespace(message_id=int(text_id))
        # Cover stayed; fall through to caption/text.

    ok = await _edit_text_or_caption(
        bot,
        chat_id=int(chat_id),
        message_id=int(text_id),
        text=text,
        parse_mode=parse_mode,
        reply_markup=reply_markup,
        disable_preview=disable_preview,
    )
    if not ok:
        return None

    if media_id and media_id != text_id:
        if end_kind == "text":
            from bot_helpers import delete_chat_message

            await delete_chat_message(
                bot, int(chat_id), int(media_id), kind="bot_own"
            )
            primary_keep = getattr(live, "last_message_id", None) or text_id
            db.set_last_message_id(int(live.id), int(primary_keep))
        elif not kinds_match:
            await _try_replace_media(
                bot,
                chat_id=int(chat_id),
                message_id=int(media_id),
                text="",
                parse_mode=parse_mode,
                reply_markup=None,
                image_file_id=image_file_id,
                image_photo=image_photo,
                photo_bytes=photo_bytes,
                animation_bytes=animation_bytes,
                video_bytes=video_bytes,
                end_kind=end_kind,
            )
        # Matching cover: leave companion media as-is.

    primary = getattr(live, "last_message_id", None) or text_id
    return SimpleNamespace(message_id=int(primary))
