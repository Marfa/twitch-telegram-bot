from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

import analytics
import metrics
from bot_helpers import _user_notifications_paused, delete_chat_message
from db import Database, Subscription
from handlers.alert_history import _vod_offset_seconds
from i18n import DEFAULT_LOCALE, delivery_fail_notice_keyboard, stored_typo_fix_keyboard, t
from twitch import (
    TwitchClient,
    find_placeholder_typos,
    fix_placeholder_typos,
    game_cover_fallback_photo_bytes,
    is_ai_game_cover_image,
    is_custom_animation_image,
    is_dynamic_alert_image,
    is_game_cover_image,
    is_stream_file_video_preview_image,
    is_stream_capture_preview_image,
    resolve_sub_image_photo,
    telegram_media_file_id,
    strip_code_around_links,
    telegram_caption_length,
    TELEGRAM_CAPTION_LIMIT,
)

logger = logging.getLogger(__name__)

_TELEGRAM_CAPTION_LIMIT = TELEGRAM_CAPTION_LIMIT


def caption_fits_telegram(text: str, *, html_mode: bool) -> bool:
    return telegram_caption_length(text, html_mode=html_mode) <= _TELEGRAM_CAPTION_LIMIT


def image_position_for_send(
    preferred: str,
    text: str,
    *,
    html_mode: bool,
) -> str:
    """Honor the saved cover position while the caption still fits one message.

    If placeholders push the visible caption over Telegram's limit, put the
    cover after the text so buttons stay on the text. The saved preference is
    left unchanged. Preview edits still track the media message id.
    """
    position = preferred if preferred in ("before", "after") else "before"
    from rich_template import template_uses_rich_markdown

    if template_uses_rich_markdown(text):
        return position
    if caption_fits_telegram(text, html_mode=html_mode):
        return position
    if position == "before":
        return "after"
    return position


def _note_split_companion(companion_ids: list[int] | None, message) -> None:
    if companion_ids is None or message is None:
        return
    mid = getattr(message, "message_id", None)
    if mid is not None:
        companion_ids.append(int(mid))


# Telegram refuses delete_message after ~48h; purge slightly earlier so it still works.
_DELETE_PREVIOUS_PURGE_AFTER = timedelta(hours=47)


def _effective_image_position(sub: Subscription) -> str:
    position = (sub.image_position or "").strip()
    if position in ("before", "after"):
        return position
    # Dynamic images always store "before" in the wizard; recover if position was lost.
    if is_dynamic_alert_image(sub.image_file_id):
        return "before"
    return ""


async def _send_photo_with_url_fallback(bot, *, chat_id: int, photo: str, **kwargs):
    """send_photo by URL; if Telegram cannot fetch the CDN, upload bytes ourselves.

    Download failures re-raise as ``BadRequest`` so callers can fall back to
    text-only instead of aborting the whole alert (e.g. dead VOD thumb URLs).
    """
    try:
        return await bot.send_photo(chat_id=chat_id, photo=photo, **kwargs)
    except BadRequest:
        if not (isinstance(photo, str) and photo.startswith(("http://", "https://"))):
            raise

        def _download() -> bytes:
            resp = requests.get(photo, timeout=20)
            resp.raise_for_status()
            return resp.content

        try:
            data = await asyncio.to_thread(_download)
        except Exception as exc:
            logger.warning("Failed to download alert image %s: %s", photo, exc)
            raise BadRequest("Failed to get http url content") from exc
        return await bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(BytesIO(data), filename="cover.jpg"),
            **kwargs,
        )

async def _resolve_chat_display_name(
    bot, sub: Subscription, *, cache: dict[int, str] | None = None
) -> str:
    if cache is not None and sub.chat_id in cache:
        return cache[sub.chat_id]
    name = str(sub.chat_id)
    try:
        chat = await bot.get_chat(sub.chat_id)
        if sub.dest_type == "dm":
            parts = [chat.first_name or "", chat.last_name or ""]
            display = " ".join(part for part in parts if part).strip()
            if display:
                name = display
            elif chat.username:
                name = f"@{chat.username}"
        elif chat.title:
            name = chat.title
        elif chat.username:
            name = f"@{chat.username}"
    except (BadRequest, Forbidden) as exc:
        logger.debug("Cannot resolve chat name for %s: %s", sub.chat_id, exc)
    except Exception:
        logger.exception("Unexpected error resolving chat name for %s", sub.chat_id)
    if cache is not None:
        cache[sub.chat_id] = name
    return name


def _message_link(chat_id: int, message_id: int, thread_id: int | None = None) -> str:
    s = str(chat_id)
    if s.startswith("-100"):
        internal = s[4:]
    else:
        internal = str(abs(chat_id))
    if thread_id:
        return f"https://t.me/c/{internal}/{thread_id}/{message_id}"
    return f"https://t.me/c/{internal}/{message_id}"


async def _deliver_alert_content(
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
    disable_link_preview: bool = False,
    disable_notification: bool = False,
    reply_markup=None,
    parse_mode: str | None = None,
    prefer_media_message_id: bool = False,
    on_media_fallback=None,
    db: Database | None = None,
    companion_ids: list[int] | None = None,
    rich: bool = False,
):
    """Send alert text, optionally with image above/below. Returns the primary message."""
    from dm_topics import flush_pending_dm_topic_user_messages
    from message_fx import message_fx_disabled

    # Private alert topics: clear user noise stashed since the last alert.
    if db is not None:
        await flush_pending_dm_topic_user_messages(bot, db, chat_id, thread_id)

    # Live alerts: deliver immediately (no typing/draft delay).
    async def _once():
        return await _deliver_alert_content_plain(
            bot,
            chat_id=chat_id,
            text=text,
            thread_id=thread_id,
            image_file_id=image_file_id,
            image_position=image_position,
            photo_bytes=photo_bytes,
            animation_bytes=animation_bytes,
            video_bytes=video_bytes,
            disable_link_preview=disable_link_preview,
            disable_notification=disable_notification,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            prefer_media_message_id=prefer_media_message_id,
            on_media_fallback=on_media_fallback,
            companion_ids=companion_ids,
            rich=rich,
        )

    with message_fx_disabled():
        return await _run_with_closed_topic_retry(
            bot, chat_id, thread_id, _once
        )


async def _deliver_alert_content_plain(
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
    disable_link_preview: bool = False,
    disable_notification: bool = False,
    reply_markup=None,
    parse_mode: str | None = None,
    prefer_media_message_id: bool = False,
    on_media_fallback=None,
    companion_ids: list[int] | None = None,
    rich: bool = False,
):
    """Send alert text, optionally with image/animation/video above/below. Returns the primary message."""
    if rich:
        from rich_message import send_alert_rich_message
        from rich_template import rich_markdown_to_plain

        markup = reply_markup
        if thread_id and markup is not None:
            from telegram import ReplyKeyboardMarkup

            if isinstance(markup, ReplyKeyboardMarkup):
                logger.error(
                    "Refusing ReplyKeyboardMarkup on topic thread_id=%s; dropping markup",
                    thread_id,
                )
                markup = None
        try:
            sent = await send_alert_rich_message(
                bot,
                chat_id=chat_id,
                text=text,
                thread_id=thread_id,
                image_file_id=image_file_id,
                image_position=image_position,
                photo_bytes=photo_bytes,
                animation_bytes=animation_bytes,
                video_bytes=video_bytes,
                disable_notification=disable_notification,
                disable_link_preview=disable_link_preview,
                reply_markup=markup,
            )
        except RetryAfter:
            raise
        except Forbidden:
            raise
        except Exception:
            logger.warning(
                "Rich alert send failed for %s; falling back to plain text",
                chat_id,
                exc_info=True,
            )
            sent = None
        if sent is not None:
            return sent
        text = rich_markdown_to_plain(text)
        parse_mode = None
        rich = False
    thread_kwargs: dict = {}
    if thread_id:
        thread_kwargs["message_thread_id"] = thread_id
    silent_kwargs: dict = {}
    if disable_notification:
        silent_kwargs["disable_notification"] = True
    markup_kwargs: dict = {}
    if reply_markup is not None:
        # Reply keyboards belong in General only — never attach to alert topics.
        from telegram import ReplyKeyboardMarkup

        if thread_id and isinstance(reply_markup, ReplyKeyboardMarkup):
            logger.error(
                "Refusing ReplyKeyboardMarkup on topic thread_id=%s; dropping markup",
                thread_id,
            )
        else:
            markup_kwargs["reply_markup"] = reply_markup
    parse_kwargs: dict = {}
    if parse_mode:
        parse_kwargs["parse_mode"] = parse_mode

    animation_file_id = None
    file_id = image_file_id
    if is_custom_animation_image(file_id):
        animation_file_id = telegram_media_file_id(file_id)
        file_id = None
    position = (image_position or "").strip()
    has_media = bool(
        (
            file_id
            or photo_bytes
            or animation_bytes
            or animation_file_id
            or video_bytes
        )
        and position in ("before", "after")
    )
    # Image posts always disable link preview (caption has no separate preview toggle).
    if has_media:
        disable_link_preview = True

    def _plain_fallback(body: str) -> str:
        import html as _html
        import re as _re

        return _html.unescape(_re.sub(r"<[^>]+>", "", body or ""))

    async def _note_media_fallback(exc: BaseException) -> None:
        if on_media_fallback is None:
            return
        try:
            await on_media_fallback(exc)
        except Exception:
            logger.warning("media fallback notify failed", exc_info=True)

    async def _photo(**photo_kwargs):
        if photo_bytes:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=InputFile(BytesIO(photo_bytes), filename="ai_cover.jpg"),
                **photo_kwargs,
            )
        return await _send_photo_with_url_fallback(
            bot, chat_id=chat_id, photo=file_id, **photo_kwargs
        )

    async def _animation(**anim_kwargs):
        if animation_file_id:
            return await bot.send_animation(
                chat_id=chat_id,
                animation=animation_file_id,
                **anim_kwargs,
            )
        # Muted H.264 MP4 as Animation — Telegram autoplays inline (no sound).
        return await bot.send_animation(
            chat_id=chat_id,
            animation=InputFile(BytesIO(animation_bytes), filename="preview.mp4"),
            width=1280,
            height=720,
            duration=30,
            **anim_kwargs,
        )

    async def _video(**video_kwargs):
        # Muted H.264 as Video. Autoplay is client-dependent (unlike Animation).
        return await bot.send_video(
            chat_id=chat_id,
            video=InputFile(BytesIO(video_bytes), filename="preview.mp4"),
            width=1280,
            height=720,
            duration=30,
            supports_streaming=True,
            **video_kwargs,
        )

    async def _send_media(**media_kwargs):
        if animation_bytes or animation_file_id:
            return await _animation(**media_kwargs)
        if video_bytes:
            return await _video(**media_kwargs)
        return await _photo(**media_kwargs)

    async def _send_text(**extra):
        text_kwargs: dict = {
            "chat_id": chat_id,
            "text": text,
            **thread_kwargs,
            **markup_kwargs,
            **parse_kwargs,
            **silent_kwargs,
            **extra,
        }
        if disable_link_preview:
            text_kwargs["disable_web_page_preview"] = True
        try:
            return await bot.send_message(**text_kwargs)
        except BadRequest as exc:
            err = str(exc).lower()
            if parse_kwargs and ("parse" in err or "entity" in err or "tag" in err):
                text_kwargs["text"] = _plain_fallback(text)
                text_kwargs.pop("parse_mode", None)
                return await bot.send_message(**text_kwargs)
            raise

    if has_media and caption_fits_telegram(text, html_mode=bool(parse_mode)):
        try:
            return await _send_media(
                caption=text,
                show_caption_above_media=(position == "after"),
                **thread_kwargs,
                **markup_kwargs,
                **parse_kwargs,
                **silent_kwargs,
            )
        except BadRequest as exc:
            if _is_topic_closed_error(exc):
                raise
            err = str(exc).lower()
            if parse_kwargs and ("parse" in err or "entity" in err or "tag" in err):
                try:
                    return await _send_media(
                        caption=_plain_fallback(text),
                        show_caption_above_media=(position == "after"),
                        **thread_kwargs,
                        **markup_kwargs,
                        **silent_kwargs,
                    )
                except BadRequest as exc2:
                    if _is_topic_closed_error(exc2):
                        raise
                    logger.warning(
                        "Media send failed for %s (%s); falling back to text-only",
                        chat_id,
                        exc2,
                    )
                    await _note_media_fallback(exc2)
            else:
                logger.warning(
                    "Media send failed for %s (%s); falling back to text-only",
                    chat_id,
                    exc,
                )
                await _note_media_fallback(exc)

    elif has_media:
        if position == "before":
            try:
                media_msg = await _send_media(**thread_kwargs, **silent_kwargs)
            except BadRequest as exc:
                if _is_topic_closed_error(exc):
                    raise
                logger.warning(
                    "Media send failed for %s (%s); falling back to text-only",
                    chat_id,
                    exc,
                )
                await _note_media_fallback(exc)
            else:
                text_msg = await _send_text()
                # Dynamic previews need the media message id for editMessageMedia.
                primary = media_msg if prefer_media_message_id else text_msg
                other = text_msg if primary is media_msg else media_msg
                _note_split_companion(companion_ids, other)
                return primary
        else:
            msg = await _send_text()
            try:
                media_msg = await _send_media(**thread_kwargs, **silent_kwargs)
            except BadRequest as exc:
                if _is_topic_closed_error(exc):
                    raise
                logger.warning(
                    "Media send failed for %s after text (%s)",
                    chat_id,
                    exc,
                )
                await _note_media_fallback(exc)
                return msg
            primary = media_msg if prefer_media_message_id else msg
            other = msg if primary is media_msg else media_msg
            _note_split_companion(companion_ids, other)
            return primary

    return await _send_text()


def _alert_pause_callback_data(sub: Subscription) -> str | None:
    sub_id = int(getattr(sub, "id", 0) or 0)
    if sub_id <= 0:
        return None
    return f"alert_pause:{sub_id}"


async def _cached_bot_username(bot, bot_data: dict | None = None) -> str:
    if bot_data is not None:
        cached = bot_data.get("bot_username")
        if isinstance(cached, str) and cached.strip():
            return cached.strip()
    me = await bot.get_me()
    raw = getattr(me, "username", None)
    username = raw.strip() if isinstance(raw, str) else ""
    if bot_data is not None and username:
        bot_data["bot_username"] = username
    return username


def _alert_chat_button_markup(
    sub: Subscription,
    lang: str,
    *,
    db: Database | None = None,
    bot_username: str = "",
) -> InlineKeyboardMarkup | None:
    import custom_buttons as cbtn

    buttons: list[InlineKeyboardButton] = []
    login = (sub.twitch_username or "").strip().lstrip("@").lower()
    legacy_style = cbtn.normalize_button_style(getattr(sub, "button_style", None))
    for btn_def in cbtn.parse_custom_buttons(getattr(sub, "custom_buttons", None)):
        url = str(btn_def.get("url") or "")
        if login and "{username}" in url:
            url = url.replace("{username}", login)
        if "{url}" in url:
            from twitch import twitch_profile_url
            import stream_platforms as sp

            ext_url = str(getattr(sub, "stream_url", "") or "").strip()
            if sp.is_external_subscription(
                stream_platform=getattr(sub, "stream_platform", None),
                twitch_user_id=sub.twitch_user_id,
            ) and ext_url:
                url = url.replace("{url}", ext_url)
            else:
                url = url.replace("{url}", twitch_profile_url(login))
        label, icon = cbtn.resolve_button_label_and_icon(
            btn_def, dest_type=getattr(sub, "dest_type", None)
        )
        buttons.append(
            cbtn.styled_inline_button(
                label,
                url=url,
                style=cbtn.delivery_button_style(
                    btn_def, legacy_style=legacy_style
                ),
                icon_custom_emoji_id=icon,
            )
        )
    remind_url = _live_remind_button_url(sub, lang, db=db, bot_username=bot_username)
    if remind_url:
        buttons.append(
            cbtn.styled_inline_button(
                t("alert_live_remind_button", lang),
                url=remind_url,
                style=legacy_style,
            )
        )
    # Callback works in private chats with the bot — DM alerts only.
    if sub.dest_type == "dm":
        pause_cb = _alert_pause_callback_data(sub)
        if pause_cb:
            buttons.append(
                cbtn.styled_inline_button(
                    t("alert_pause_button", lang),
                    callback_data=pause_cb,
                    style=legacy_style,
                )
            )
    if not buttons:
        return None
    # Always 2 per row (custom + chat + live-remind + pause share the same grid).
    return InlineKeyboardMarkup(cbtn.chunk_buttons(buttons, per_row=2))


_SHARE_PURPOSE_LIVE_REMIND = "live_remind"


def _live_default_share_snapshot(sub: Subscription, lang: str) -> dict:
    """Share snapshot: stream-start alert for the same channel, other settings default."""
    return {
        "twitch_username": sub.twitch_username,
        "twitch_user_id": sub.twitch_user_id,
        "message_template": t("import_default_template", lang),
        "dest_type": "dm",
        "chat_id": sub.owner_id,
        "thread_id": None,
        "delete_previous": False,
        "notify_delete_fail": False,
        "disable_link_preview": False,
        "strip_name_mentions": False,
        "attach_chat_button": False,
        "attach_live_remind_button": False,
        "custom_buttons": "[]",
        "delay_minutes": 0,
        "suppress_repeat_minutes": 0,
        "schedule_reminder_minutes": 0,
        "schedule_reminder_configured": False,
        "ignore_keywords": "",
        "use_global_ignore": False,
        "image_file_id": None,
        "image_position": "",
        "notify_on_live": True,
        "notify_on_end": False,
        "notify_on_category_change": False,
        "delete_other_alerts": False,
    }


def _live_remind_button_url(
    sub: Subscription,
    lang: str,
    *,
    db: Database | None,
    bot_username: str,
) -> str | None:
    if not db or not bot_username:
        return None
    if not getattr(sub, "attach_live_remind_button", False):
        return None
    is_upcoming = (
        int(sub.schedule_reminder_minutes or 0) > 0
        and not sub.notify_on_live
        and not sub.notify_on_end
        and not sub.notify_on_category_change
    )
    if not is_upcoming:
        return None
    import beta as beta_features

    if not beta_features.is_enabled(db, sub.owner_id, "share-alerts"):
        return None
    token = db.ensure_alert_share_token(
        sub.owner_id,
        sub.id,
        _live_default_share_snapshot(sub, lang),
        purpose=_SHARE_PURPOSE_LIVE_REMIND,
    )
    return f"https://t.me/{bot_username}?start=share_{token}"


# ponytail: in-memory dedupe; resets on restart (acceptable for owner DM notices).
_DELIVERY_FAIL_NOTICE_COOLDOWN = timedelta(hours=24)
_delivery_fail_notified: dict[int, datetime] = {}
_MEDIA_FALLBACK_NOTICE_COOLDOWN = timedelta(hours=24)
_media_fallback_notified: dict[int, datetime] = {}

_USER_BLOCKED_NEEDLES = (
    "blocked by the user",
    "user is deactivated",
    "user is deleted",
    # setChatMenuButton / some private chats — account gone, same as deactivated.
    "user not found",
)
_CHAT_UNREACHABLE_NEEDLES = (
    "chat not found",
    "bot is not a member",
    "bot was kicked",
    "have no rights to send",
    "not enough rights",
    "need administrator rights",
    "group chat was deleted",
    "channel chat was deleted",
    "peer_id_invalid",
    "chat_id is empty",
)


def _exc_text(exc: BaseException) -> str:
    return str(exc).lower()


def _is_user_blocked_error(exc: BaseException) -> bool:
    msg = _exc_text(exc)
    return any(n in msg for n in _USER_BLOCKED_NEEDLES)


def _is_chat_unreachable_error(exc: BaseException) -> bool:
    msg = _exc_text(exc)
    return any(n in msg for n in _CHAT_UNREACHABLE_NEEDLES)


def _is_topic_closed_error(exc: BaseException) -> bool:
    # Thread-only; do not treat as chat-unreachable (other topics may still work).
    return "topic_closed" in _exc_text(exc)


# Uncleared forum open/close service lines from our bot (chat_id, thread_id) → message ids.
# Close lines sometimes refuse delete while the topic stays closed; flush after next reopen.
_pending_topic_svc_deletes: dict[tuple[int, int], list[int]] = {}
_PENDING_TOPIC_SVC_CAP = 10


def _topic_svc_key(chat_id: int, thread_id: int) -> tuple[int, int]:
    return (int(chat_id), int(thread_id))


def _note_topic_svc_delete(chat_id: int, thread_id: int, message_id: int) -> None:
    key = _topic_svc_key(chat_id, thread_id)
    ids = _pending_topic_svc_deletes.setdefault(key, [])
    mid = int(message_id)
    if mid not in ids:
        ids.append(mid)
    if len(ids) > _PENDING_TOPIC_SVC_CAP:
        _pending_topic_svc_deletes[key] = ids[-_PENDING_TOPIC_SVC_CAP:]


def reset_pending_topic_svc_deletes() -> None:
    """Test helper — clear stashed topic open/close service message ids."""
    _pending_topic_svc_deletes.clear()


async def _flush_pending_topic_svc_deletes(bot, chat_id: int, thread_id: int) -> None:
    """Best-effort delete of stashed open/close service lines for this topic."""
    key = _topic_svc_key(chat_id, thread_id)
    ids = _pending_topic_svc_deletes.pop(key, [])
    for mid in ids:
        try:
            await delete_chat_message(bot, chat_id, mid, kind="bot_own")
        except (BadRequest, Forbidden) as exc:
            logger.info(
                "Cannot delete stashed topic service msg %s in %s/%s: %s",
                mid,
                chat_id,
                thread_id,
                exc,
            )
            _note_topic_svc_delete(chat_id, thread_id, mid)


async def delete_bot_topic_toggle_service_message(update, context) -> None:
    """Remove our forum topic reopened/closed service lines so they do not clutter."""
    msg = update.effective_message
    if not msg:
        return
    is_reopened = bool(getattr(msg, "forum_topic_reopened", None))
    is_closed = bool(getattr(msg, "forum_topic_closed", None))
    if not is_reopened and not is_closed:
        return
    from_user = getattr(msg, "from_user", None)
    if from_user is None or getattr(from_user, "id", None) != context.bot.id:
        return
    from dm_topics import GENERAL_TOPIC_ID

    chat_id = int(msg.chat_id)
    thread_id = int(getattr(msg, "message_thread_id", None) or GENERAL_TOPIC_ID)
    # After reopen, also clear a prior close line that could not be deleted while closed.
    if is_reopened:
        await _flush_pending_topic_svc_deletes(context.bot, chat_id, thread_id)
    try:
        await delete_chat_message(
            context.bot, chat_id, msg.message_id, kind="bot_own"
        )
    except (BadRequest, Forbidden) as exc:
        logger.info(
            "Cannot delete topic %s service msg %s in %s/%s: %s",
            "reopened" if is_reopened else "closed",
            msg.message_id,
            chat_id,
            thread_id,
            exc,
        )
        _note_topic_svc_delete(chat_id, thread_id, msg.message_id)


async def _reopen_closed_forum_topic(bot, chat_id: int, thread_id: int) -> bool:
    """Temporarily reopen a closed forum topic. Needs can_manage_topics (or topic creator)."""
    from dm_topics import GENERAL_TOPIC_ID

    try:
        if int(thread_id) == GENERAL_TOPIC_ID:
            await bot.reopen_general_forum_topic(chat_id=chat_id)
        else:
            await bot.reopen_forum_topic(
                chat_id=chat_id, message_thread_id=int(thread_id)
            )
        # Prior close service line often deletes only after the topic is open again.
        await _flush_pending_topic_svc_deletes(bot, chat_id, int(thread_id))
        return True
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot reopen closed topic chat=%s thread=%s: %s",
            chat_id,
            thread_id,
            exc,
        )
        return False


async def _close_forum_topic_quiet(bot, chat_id: int, thread_id: int) -> None:
    """Best-effort re-close after a closed-topic send. Log and continue on failure."""
    from dm_topics import GENERAL_TOPIC_ID

    try:
        if int(thread_id) == GENERAL_TOPIC_ID:
            await bot.close_general_forum_topic(chat_id=chat_id)
        else:
            await bot.close_forum_topic(
                chat_id=chat_id, message_thread_id=int(thread_id)
            )
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot re-close topic chat=%s thread=%s: %s",
            chat_id,
            thread_id,
            exc,
        )


async def _run_with_closed_topic_retry(bot, chat_id: int, thread_id: int | None, send_once):
    """On Topic_closed: reopen → retry send → close again. Else run send_once once."""
    try:
        return await send_once()
    except BadRequest as exc:
        if not thread_id or not _is_topic_closed_error(exc):
            raise
        tid = int(thread_id)
        if not await _reopen_closed_forum_topic(bot, chat_id, tid):
            raise
        try:
            return await send_once()
        finally:
            await _close_forum_topic_quiet(bot, chat_id, tid)


def test_fail_user_text(exc: BaseException, lang: str) -> str:
    if _is_topic_closed_error(exc):
        return t("test_failed_topic_closed", lang)
    return t("test_failed", lang)


def delivery_fail_reason_text(exc: BaseException, lang: str) -> str:
    if _is_topic_closed_error(exc):
        return t("delivery_fail_reason_topic_closed", lang)
    return str(exc)


def _block_context(sub: Subscription, *, alert_type: str = "live") -> dict[str, Any]:
    return {
        "dest_type": sub.dest_type,
        "alert_type": alert_type,
        "subscription_id": sub.id,
        "twitch_username": sub.twitch_username,
    }


def _mark_destination_unreachable(
    db: Database,
    sub: Subscription,
    exc: BaseException,
    *,
    alert_type: str = "live",
) -> None:
    props = _block_context(sub, alert_type=alert_type)
    if sub.dest_type == "dm":
        if _is_user_blocked_error(exc) or _is_chat_unreachable_error(exc):
            apply_user_blocked(db, sub.chat_id, source="delivery", properties=props)
        return
    if _is_chat_unreachable_error(exc):
        apply_chat_unreachable(db, sub.chat_id)
        return
    if _is_user_blocked_error(exc):
        apply_user_blocked(db, sub.owner_id, source="delivery", properties=props)


def resume_delivery_for_chat(db: Database, chat_id: int) -> int:
    """Clear delivery_paused for chat; re-enable via active-subscription gate."""
    import premium as prem

    resumed = 0
    for sub in db.list_delivery_paused_for_chat(chat_id):
        can = prem.may_enable_subscription(
            db,
            sub.owner_id,
            demo=bool(sub.is_demo),
            twitch_username=sub.twitch_username,
        )
        db.clear_delivery_paused(sub.id, enabled=can)
        if can:
            resumed += 1
    return resumed


def user_block_analytics_props(db: Database, user_id: int) -> dict[str, Any]:
    """DB context for bot_blocked (esp. my_chat_member, which has no delivery props)."""
    import premium as prem

    props: dict[str, Any] = {}
    subs: list[Any] = []
    enabled: list[Any] = []
    has_demo = False
    promo_only = False
    get_subs = getattr(db, "get_subscriptions_by_owner", None)
    if callable(get_subs):
        subs = list(get_subs(user_id) or [])
        enabled = [s for s in subs if getattr(s, "enabled", False)]
        has_demo = any(bool(getattr(s, "is_demo", False)) for s in subs)
        promo_only = len(subs) == 1 and prem.is_promo_channel(
            getattr(subs[0], "twitch_username", None), db
        )
        props["active_subs"] = len(enabled)
        props["total_subs"] = len(subs)
        props["has_demo_sub"] = has_demo
        props["from_import"] = any(
            bool(getattr(s, "from_twitch_sync", False)) for s in subs
        )
        props["welcome_seed_only"] = promo_only and not bool(
            getattr(subs[0], "enabled", False)
        )
    try:
        props["notifications_paused"] = bool(_user_notifications_paused(db, user_id))
    except Exception:
        pass
    props["had_alert_ever"] = False
    list_hist = getattr(db, "list_alert_history", None)
    if callable(list_hist):
        history = list_hist(user_id, limit=1) or []
        if history:
            props["had_alert_ever"] = True
            last = history[0]
            props["last_alert_type"] = getattr(last, "alert_type", None)
            props["last_alert_channel"] = getattr(last, "twitch_username", None)
            try:
                sent = datetime.fromisoformat(
                    str(last.sent_at).replace("Z", "+00:00")
                )
                if sent.tzinfo is None:
                    sent = sent.replace(tzinfo=timezone.utc)
                age_h = (
                    datetime.now(timezone.utc) - sent.astimezone(timezone.utc)
                ).total_seconds() / 3600
                props["last_alert_age_hours"] = round(max(0.0, age_h), 2)
            except (TypeError, ValueError, AttributeError):
                pass
    get_first = getattr(db, "get_user_first_seen", None)
    if callable(get_first):
        try:
            first = get_first(user_id)
            if first is not None:
                if getattr(first, "tzinfo", None) is None:
                    first = first.replace(tzinfo=timezone.utc)
                minutes = (
                    datetime.now(timezone.utc) - first.astimezone(timezone.utc)
                ).total_seconds() / 60.0
                props["minutes_since_first_start"] = round(max(0.0, minutes), 1)
        except Exception:
            pass
    from outbound_messages import last_outbound

    tracked = last_outbound(user_id)
    if tracked is not None:
        kind, sent_at = tracked
        props["last_bot_message_kind"] = kind
        props["seconds_since_last_bot_message"] = round(
            max(0.0, time.time() - sent_at), 1
        )
    elif "last_alert_age_hours" in props:
        alert_kind = props.get("last_alert_type") or "unknown"
        props["last_bot_message_kind"] = f"alert_{alert_kind}"
        props["seconds_since_last_bot_message"] = round(
            float(props["last_alert_age_hours"]) * 3600, 1
        )
    get_locale = getattr(db, "get_user_locale", None)
    locale = None
    if callable(get_locale):
        try:
            locale = get_locale(user_id)
        except Exception:
            pass
    if not locale:
        step = "language_pick"
    elif not subs:
        step = "welcome"
    elif not enabled:
        step = "demo_paused" if (has_demo or promo_only) else "alerts_paused"
    elif not props.get("had_alert_ever"):
        step = "demo_enabled" if (has_demo or promo_only) else "alerts_enabled"
    else:
        step = "active"
    props["onboarding_step"] = step
    get_start_arg = getattr(db, "get_user_start_arg", None)
    if callable(get_start_arg):
        try:
            start_arg = get_start_arg(user_id)
            if start_arg:
                props["start_arg"] = start_arg
        except Exception:
            pass
    return props


def apply_user_blocked(
    db: Database,
    user_id: int,
    *,
    source: str = "unknown",
    properties: dict[str, Any] | None = None,
    analytics_event: str = "bot_blocked",
) -> int:
    already = db.is_bot_blocked(user_id)
    db.set_bot_blocked(user_id, True)
    if not already:
        props: dict[str, Any] = {"source": source}
        try:
            props.update(user_block_analytics_props(db, user_id))
        except Exception:
            logger.debug("bot_blocked enrichment failed", exc_info=True)
        if properties:
            props.update(properties)
        analytics.capture(user_id, analytics_event, props)
    return db.pause_delivery_for_chat(user_id)


def clear_user_blocked(db: Database, user_id: int) -> int:
    was_blocked = db.is_bot_blocked(user_id)
    db.set_bot_blocked(user_id, False)
    db.set_chat_unreachable(user_id, False)
    if was_blocked:
        analytics.capture(user_id, "bot_unblocked")
    return resume_delivery_for_chat(db, user_id)


def apply_chat_unreachable(db: Database, chat_id: int) -> int:
    db.set_chat_unreachable(chat_id, True)
    return db.pause_delivery_for_chat(chat_id)


def clear_chat_unreachable(db: Database, chat_id: int) -> int:
    db.set_chat_unreachable(chat_id, False)
    return resume_delivery_for_chat(db, chat_id)


def _delivery_fail_notice_due(sub_id: int, *, now: datetime | None = None) -> bool:
    last = _delivery_fail_notified.get(sub_id)
    if last is None:
        return True
    at = now or datetime.now(timezone.utc)
    return at - last >= _DELIVERY_FAIL_NOTICE_COOLDOWN


def _media_fallback_notice_due(sub_id: int, *, now: datetime | None = None) -> bool:
    last = _media_fallback_notified.get(sub_id)
    if last is None:
        return True
    at = now or datetime.now(timezone.utc)
    return at - last >= _MEDIA_FALLBACK_NOTICE_COOLDOWN


def _delivery_fail_chat_label(display_name: str, chat_id: int) -> str:
    cid = str(chat_id)
    if display_name == cid:
        return cid
    return f"{display_name} ({chat_id})"


def _owner_typo_report(
    db: Database, owner_id: int
) -> tuple[list[tuple[str, str]], list[Subscription]]:
    seen_typos: set[tuple[str, str]] = set()
    typo_lines: list[tuple[str, str]] = []
    affected: list[Subscription] = []
    for sub in db.get_subscriptions_by_owner(owner_id):
        typos = find_placeholder_typos(sub.message_template)
        if not typos:
            continue
        affected.append(sub)
        for pair in typos:
            if pair in seen_typos:
                continue
            seen_typos.add(pair)
            typo_lines.append(pair)
    return typo_lines, affected


def _format_stored_typo_notice(
    db: Database,
    owner_id: int,
    lang: str,
    typo_lines: list[tuple[str, str]],
    affected: list[Subscription],
) -> str:
    from handlers.subscriptions import _alert_type_from_sub, _alert_type_label, _owner_sub_number

    typos = "\n".join(
        t(
            "template_typo_item",
            lang,
            found=html.escape(found),
            suggested=html.escape(suggested),
        )
        for found, suggested in typo_lines
    )
    subs = "\n".join(
        t(
            "stored_typo_notice_sub",
            lang,
            sub_id=_owner_sub_number(db, owner_id, sub.id),
            username=html.escape(sub.twitch_username),
            alert_type=html.escape(
                _alert_type_label(_alert_type_from_sub(sub), lang)
            ),
        )
        for sub in affected
    )
    return t("stored_typo_notice_prompt", lang, typos=typos, subs=subs)


async def _maybe_offer_topics_intro(bot, db: Database, owner_id: int) -> None:
    """One-time DM after first alert for legacy users who still have topics off.

    New users get topics_enabled on insert — they never see this prompt.
    """
    if db.is_topics_enabled(owner_id):
        return
    if db.is_bot_blocked(owner_id):
        return
    if not db.mark_topics_intro_sent(owner_id):
        return
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    from i18n import topics_intro_keyboard

    try:
        await bot.send_message(
            owner_id,
            t("topics_intro", lang),
            reply_markup=topics_intro_keyboard(lang),
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot send topics intro to owner %s: %s", owner_id, exc
        )


async def _maybe_offer_premium_trial(bot, db: Database, owner_id: int) -> None:
    """One-shot trial offer after the user has received a delivered alert."""
    import premium as prem
    import analytics
    from i18n import premium_trial_offer_keyboard

    if db.is_bot_blocked(owner_id):
        return
    if not callable(getattr(db, "get_premium_trial_offer_sent", None)):
        return
    if db.get_premium_trial_offer_sent(owner_id):
        return
    prem.ensure_trial_expired(db, owner_id)
    st = prem.get_status(db, owner_id)
    if st.trial_used or st.trial_active or st.has_full_plan or st.has_active_features:
        return
    if not prem.user_has_delivered_alert(db, owner_id):
        return
    db.set_premium_trial_offer_sent(owner_id, True)
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    analytics.capture(owner_id, "premium_trial_offer_shown", {})
    try:
        await bot.send_message(
            owner_id,
            t("premium_trial_offer", lang, days=prem.trial_days()),
            reply_markup=premium_trial_offer_keyboard(lang),
            disable_web_page_preview=True,
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot send premium trial offer to owner %s: %s", owner_id, exc
        )


async def _maybe_notify_stored_template_typos(
    bot,
    db: Database,
    sub: Subscription,
) -> None:
    if not find_placeholder_typos(sub.message_template):
        return
    if not db.mark_template_typo_notice_sent(sub.owner_id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    typo_lines, affected = _owner_typo_report(db, sub.owner_id)
    if not typo_lines:
        return
    try:
        await bot.send_message(
            sub.owner_id,
            _format_stored_typo_notice(db, sub.owner_id, lang, typo_lines, affected),
            parse_mode=ParseMode.HTML,
            reply_markup=stored_typo_fix_keyboard(lang),
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot notify owner %s about template typos: %s",
            sub.owner_id,
            exc,
        )


async def on_stored_template_typo_fix(update, context) -> None:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    if not query.data.endswith(":1"):
        await query.edit_message_reply_markup(reply_markup=None)
        return

    fixed = 0
    for sub in db.get_subscriptions_by_owner(owner_id):
        if not find_placeholder_typos(sub.message_template):
            continue
        template = fix_placeholder_typos(sub.message_template)
        template = strip_code_around_links(template)
        if db.update_subscription(sub.id, owner_id, message_template=template):
            fixed += 1
    await query.edit_message_reply_markup(reply_markup=None)
    if fixed:
        await context.bot.send_message(owner_id, t("stored_typo_fixed", lang))


async def _maybe_notify_delivery_failure(
    bot,
    db: Database,
    sub: Subscription,
    exc: BaseException,
) -> None:
    from handlers.subscriptions import _owner_sub_number

    if sub.dest_type == "dm":
        return
    if db.is_bot_blocked(sub.owner_id):
        return
    if not _delivery_fail_notice_due(sub.id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    chat_label = _delivery_fail_chat_label(
        await _resolve_chat_display_name(bot, sub), sub.chat_id
    )
    notice_kwargs = dict(
        sub_id=_owner_sub_number(db, sub.owner_id, sub.id),
        twitch_username=sub.twitch_username,
        chat_name=chat_label,
    )
    if _is_topic_closed_error(exc):
        notice = t("delivery_fail_notice_topic_closed", lang, **notice_kwargs)
    else:
        notice = t(
            "delivery_fail_notice",
            lang,
            reason=delivery_fail_reason_text(exc, lang),
            **notice_kwargs,
        )
    try:
        await bot.send_message(
            sub.owner_id,
            notice,
            reply_markup=delivery_fail_notice_keyboard(sub.id, lang),
        )
        _delivery_fail_notified[sub.id] = datetime.now(timezone.utc)
    except (BadRequest, Forbidden) as notify_exc:
        if _is_user_blocked_error(notify_exc):
            apply_user_blocked(
                db,
                sub.owner_id,
                source="delivery_fail_notice",
                properties=_block_context(sub),
            )
        logger.warning(
            "Cannot notify owner %s about delivery failure: %s",
            sub.owner_id,
            notify_exc,
        )


async def _maybe_notify_media_fallback(
    bot,
    db: Database,
    sub: Subscription,
    exc: BaseException,
) -> None:
    """DM owner when alert media could not be posted and text-only was used."""
    from handlers.subscriptions import _owner_sub_number

    # Private Telegram DM: no rights issue to report.
    if sub.dest_type == "dm":
        return
    if db.is_bot_blocked(sub.owner_id):
        return
    if not _media_fallback_notice_due(sub.id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    chat_label = _delivery_fail_chat_label(
        await _resolve_chat_display_name(bot, sub), sub.chat_id
    )
    notice = t(
        "media_fallback_notice",
        lang,
        sub_id=_owner_sub_number(db, sub.owner_id, sub.id),
        twitch_username=sub.twitch_username,
        chat_name=chat_label,
        reason=str(exc),
    )
    try:
        await bot.send_message(sub.owner_id, notice)
        _media_fallback_notified[sub.id] = datetime.now(timezone.utc)
        analytics.capture(
            sub.owner_id,
            "media_fallback_notice",
            properties=_block_context(sub),
        )
    except (BadRequest, Forbidden) as notify_exc:
        if _is_user_blocked_error(notify_exc):
            apply_user_blocked(
                db,
                sub.owner_id,
                source="media_fallback_notice",
                properties=_block_context(sub),
            )
        logger.warning(
            "Cannot notify owner %s about media fallback: %s",
            sub.owner_id,
            notify_exc,
        )


def _is_message_already_gone_delete_error(exc: BaseException) -> bool:
    """True when Telegram says the target message is already missing (e.g. deleted by hand)."""
    err = str(exc).lower()
    return any(
        token in err
        for token in (
            "message to delete not found",
            "message not found",
            "message can't be found",
            "message_id_invalid",
        )
    )


async def _notify_delete_fail(
    bot,
    db: Database,
    *,
    owner_id: int,
    chat_id: int,
    message_id: int,
    thread_id: int | None,
) -> None:
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    link = _message_link(chat_id, message_id, thread_id)
    try:
        await bot.send_message(
            owner_id,
            t("delete_fail_notice", lang, link=link),
        )
    except (BadRequest, Forbidden) as notify_exc:
        logger.warning(
            "Cannot notify owner %s about delete failure: %s",
            owner_id,
            notify_exc,
        )


async def _delete_one_previous_message(
    bot,
    db: Database,
    *,
    chat_id: int,
    message_id: int,
    thread_id: int | None,
    owner_id: int,
) -> bool:
    try:
        await delete_chat_message(
            bot, chat_id, message_id, kind="bot_own"
        )
        return True
    except (BadRequest, Forbidden) as exc:
        # Already gone (manual delete, race, purge) — treat as cleaned up, do not notify.
        if _is_message_already_gone_delete_error(exc):
            return True
        logger.warning(
            "Cannot delete message %s in %s: %s",
            message_id,
            chat_id,
            exc,
        )
        await _notify_delete_fail(
            bot,
            db,
            owner_id=owner_id,
            chat_id=chat_id,
            message_id=message_id,
            thread_id=thread_id,
        )
        return False


async def _delete_previous_before_send(
    bot,
    db: Database,
    sub: Subscription,
    *,
    skip_message_ids: set[int] | None = None,
) -> None:
    """Delete prior bot alerts for the same streamer in this chat/topic.

    Template id and alert type do not matter — only twitch_user_id (plus owner,
    chat_id, thread_id). Messages for other streamers are left alone.
    """
    to_delete: list[tuple[int, int]] = []
    seen_msg: set[int] = set()

    skip_ids = skip_message_ids or set()

    def _queue(owner_sub_id: int, message_id: int | None) -> None:
        if not message_id or message_id in seen_msg:
            return
        if int(message_id) in skip_ids:
            return
        to_delete.append((owner_sub_id, int(message_id)))
        seen_msg.add(int(message_id))

    _queue(sub.id, sub.last_message_id)
    _queue(sub.id, getattr(sub, "last_companion_message_id", None))
    for sibling in db.get_subscriptions_by_owner(sub.owner_id):
        if sibling.id == sub.id:
            continue
        if sibling.twitch_user_id != sub.twitch_user_id:
            continue
        if sibling.chat_id != sub.chat_id:
            continue
        if (sibling.thread_id or None) != (sub.thread_id or None):
            continue
        _queue(sibling.id, sibling.last_message_id)
        _queue(sibling.id, getattr(sibling, "last_companion_message_id", None))
    for owner_sub_id, message_id in to_delete:
        ok = await _delete_one_previous_message(
            bot,
            db,
            chat_id=sub.chat_id,
            message_id=message_id,
            thread_id=sub.thread_id,
            owner_id=sub.owner_id,
        )
        if not ok:
            continue
        if owner_sub_id != sub.id:
            db.set_last_message_id(owner_sub_id, None)
            sibling = db.get_subscription_by_id(owner_sub_id)
            if (
                sibling
                and sibling.pinned_message_id
                and sibling.pinned_message_id == message_id
            ):
                db.set_pinned_message_id(owner_sub_id, None)
        elif (
            sub.pinned_message_id
            and sub.pinned_message_id == message_id
        ):
            db.set_pinned_message_id(sub.id, None)


async def _unpin_one_message(bot, *, chat_id: int, message_id: int) -> bool:
    try:
        await bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
        return True
    except (BadRequest, Forbidden) as exc:
        err = str(exc).lower()
        # Already gone / not pinned — treat as cleaned up.
        if any(
            token in err
            for token in (
                "message to unpin not found",
                "message can't be unpinned",
                "message not found",
                "chat not found",
            )
        ):
            return True
        logger.warning(
            "Cannot unpin message %s in %s: %s",
            message_id,
            chat_id,
            exc,
        )
        return False


def _is_bot_pin_service_message(msg, bot_id: int, db: Database | None) -> bool:
    """True when the service message is our alert pin («bot pinned a …»)."""
    pinned = getattr(msg, "pinned_message", None)
    if not pinned:
        return False
    from_user = getattr(msg, "from_user", None)
    if from_user is not None and getattr(from_user, "id", None) == bot_id:
        return True
    pinned_from = getattr(pinned, "from_user", None)
    if pinned_from is not None and getattr(pinned_from, "id", None) == bot_id:
        return True
    # Channels often omit from_user on the service post; match tracked alert pins.
    if db is None:
        return False
    chat_id = getattr(msg, "chat_id", None)
    pinned_id = getattr(pinned, "message_id", None)
    if chat_id is None or pinned_id is None:
        return False
    return any(
        sub.chat_id == chat_id and sub.pinned_message_id == pinned_id
        for sub in db.get_subs_with_pinned_message()
    )


async def delete_bot_pin_service_message(update, context) -> None:
    """Remove Telegram's «bot pinned a video/message» service line after we pin."""
    msg = update.effective_message
    if not msg or not getattr(msg, "pinned_message", None):
        return
    db = context.application.bot_data.get("db")
    if not _is_bot_pin_service_message(msg, context.bot.id, db):
        return
    try:
        await delete_chat_message(
            context.bot, msg.chat_id, msg.message_id, kind="bot_own"
        )
    except (BadRequest, Forbidden) as exc:
        logger.info(
            "Cannot delete pin service message %s in %s: %s",
            msg.message_id,
            msg.chat_id,
            exc,
        )


async def _pin_after_send(
    bot, db: Database, sub: Subscription, message_id: int
) -> None:
    old_pin = getattr(sub, "pinned_message_id", None)
    if old_pin and old_pin != message_id:
        await _unpin_one_message(bot, chat_id=sub.chat_id, message_id=old_pin)
    try:
        await bot.pin_chat_message(
            chat_id=sub.chat_id,
            message_id=message_id,
            disable_notification=True,
        )
        db.set_pinned_message_id(sub.id, message_id)
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot pin message %s in %s: %s",
            message_id,
            sub.chat_id,
            exc,
        )


async def unpin_stream_alert_messages(
    bot, db: Database, twitch_user_id: str
) -> None:
    """Unpin bot alerts for a streamer when the stream ends (any row with a pin id)."""
    for sub in db.get_subs_with_pinned_message(twitch_user_id):
        if sub.dest_type == "dm":
            continue
        pinned_id = getattr(sub, "pinned_message_id", None)
        if not pinned_id:
            continue
        if await _unpin_one_message(bot, chat_id=sub.chat_id, message_id=pinned_id):
            db.set_pinned_message_id(sub.id, None)


async def unpin_orphaned_alert_pins(
    bot, db: Database, *, live_user_ids: set[str]
) -> None:
    """Unpin leftover alert pins for streamers who are not live (cold start / missed offline)."""
    for sub in db.get_subs_with_pinned_message():
        if sub.dest_type == "dm":
            continue
        uid = str(sub.twitch_user_id or "").strip()
        if not uid or uid in live_user_ids:
            continue
        pinned_id = getattr(sub, "pinned_message_id", None)
        if not pinned_id:
            continue
        if await _unpin_one_message(bot, chat_id=sub.chat_id, message_id=pinned_id):
            db.set_pinned_message_id(sub.id, None)


async def unpin_subscription_alert(bot, db: Database, sub: Subscription) -> None:
    """Unpin one subscription's stored alert pin, if any."""
    if sub.dest_type == "dm":
        return
    pinned_id = getattr(sub, "pinned_message_id", None)
    if not pinned_id:
        return
    if await _unpin_one_message(bot, chat_id=sub.chat_id, message_id=pinned_id):
        db.set_pinned_message_id(sub.id, None)


async def purge_stale_previous_messages(context) -> None:
    """Delete tracked alert messages before Telegram's ~48h delete window closes."""
    db: Database = context.application.bot_data["db"]
    bot = context.bot
    cutoff = datetime.now(timezone.utc) - _DELETE_PREVIOUS_PURGE_AFTER
    due = db.get_subs_due_previous_message_purge(cutoff)
    if not due:
        return
    purged = 0
    for sub in due:
        if not sub.last_message_id:
            continue
        await _delete_one_previous_message(
            bot,
            db,
            chat_id=sub.chat_id,
            message_id=sub.last_message_id,
            thread_id=sub.thread_id,
            owner_id=sub.owner_id,
        )
        companion_id = getattr(sub, "last_companion_message_id", None)
        if companion_id and int(companion_id) != int(sub.last_message_id):
            await _delete_one_previous_message(
                bot,
                db,
                chat_id=sub.chat_id,
                message_id=int(companion_id),
                thread_id=sub.thread_id,
                owner_id=sub.owner_id,
            )
        # Clear either way — undeletable/gone messages must not be retried forever.
        db.set_last_message_id(sub.id, None)
        purged += 1
    if purged:
        logger.info("Purged %s stale previous alert message(s)", purged)


async def _probe_alert_message_exists(
    bot,
    db: Database,
    sub: Subscription,
    *,
    lang: str | None = None,
    bot_username: str | None = None,
) -> bool:
    """True if last_message_id still exists (Bot API probe via edit_reply_markup)."""
    mid = getattr(sub, "last_message_id", None)
    if mid is None:
        return False
    locale = lang or db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    markup = _alert_chat_button_markup(
        sub, locale, db=db, bot_username=bot_username
    )
    try:
        await bot.edit_message_reply_markup(
            chat_id=sub.chat_id,
            message_id=int(mid),
            reply_markup=markup,
        )
        return True
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return True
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
            "Overlap probe failed for sub %s mid %s: %s",
            sub.id,
            mid,
            exc,
        )
        return True
    except Forbidden:
        return True


def _discord_link_buttons(
    sub: Subscription,
    lang: str,
    *,
    db: Database | None = None,
    bot_username: str = "",
) -> list[tuple[str, str]]:
    """URL-only buttons for Discord (no callback / web_app)."""
    import custom_buttons as cbtn

    out: list[tuple[str, str]] = []
    login = (sub.twitch_username or "").strip().lstrip("@").lower()
    for btn_def in cbtn.parse_custom_buttons(getattr(sub, "custom_buttons", None)):
        url = str(btn_def.get("url") or "")
        if login and "{username}" in url:
            url = url.replace("{username}", login)
        if "{url}" in url:
            from twitch import twitch_profile_url
            import stream_platforms as sp

            ext_url = str(getattr(sub, "stream_url", "") or "").strip()
            if sp.is_external_subscription(
                stream_platform=getattr(sub, "stream_platform", None),
                twitch_user_id=sub.twitch_user_id,
            ) and ext_url:
                url = url.replace("{url}", ext_url)
            else:
                url = url.replace("{url}", twitch_profile_url(login))
        label, _icon = cbtn.resolve_button_label_and_icon(
            btn_def, dest_type=getattr(sub, "dest_type", None) or "discord"
        )
        if label and url:
            out.append((label[:80], url))
    remind_url = _live_remind_button_url(sub, lang, db=db, bot_username=bot_username)
    if remind_url:
        out.append((t("alert_live_remind_button", lang), remind_url))
    return out


async def _discord_delete_previous(db: Database, sub: Subscription, webhook_url: str) -> None:
    import discord_webhook as dwh
    from token_crypto import try_decrypt_secret

    to_delete: list[tuple[int, int]] = []
    seen: set[int] = set()
    if sub.last_message_id and sub.last_message_id not in seen:
        to_delete.append((sub.id, int(sub.last_message_id)))
        seen.add(int(sub.last_message_id))
    for sibling in db.get_subscriptions_by_owner(sub.owner_id):
        if sibling.id == sub.id:
            continue
        if sibling.dest_type != "discord":
            continue
        if sibling.twitch_user_id != sub.twitch_user_id:
            continue
        if not sibling.last_message_id or int(sibling.last_message_id) in seen:
            continue
        plain = try_decrypt_secret(str(getattr(sibling, "discord_webhook", "") or ""))
        if not plain or plain != webhook_url:
            continue
        to_delete.append((sibling.id, int(sibling.last_message_id)))
        seen.add(int(sibling.last_message_id))
    for owner_sub_id, message_id in to_delete:
        ok = await asyncio.to_thread(
            dwh.delete_webhook_message, webhook_url, message_id
        )
        if ok and owner_sub_id != sub.id:
            db.set_last_message_id(owner_sub_id, None)


async def _maybe_notify_discord_delivery_failure(
    bot,
    db: Database,
    sub: Subscription,
    *,
    reason: str,
    webhook_mask: str,
) -> None:
    from handlers.subscriptions import _owner_sub_number

    if db.is_bot_blocked(sub.owner_id):
        return
    if not _delivery_fail_notice_due(sub.id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    notice = t(
        "delivery_fail_notice_discord",
        lang,
        sub_id=_owner_sub_number(db, sub.owner_id, sub.id),
        twitch_username=sub.twitch_username,
        webhook=webhook_mask,
        reason=reason,
    )
    try:
        await bot.send_message(
            sub.owner_id,
            notice,
            reply_markup=delivery_fail_notice_keyboard(sub.id, lang),
        )
        _delivery_fail_notified[sub.id] = datetime.now(timezone.utc)
    except (BadRequest, Forbidden) as notify_exc:
        if _is_user_blocked_error(notify_exc):
            apply_user_blocked(
                db,
                sub.owner_id,
                source="delivery_fail_notice",
                properties=_block_context(sub),
            )
        logger.warning(
            "Cannot notify owner %s about Discord delivery failure: %s",
            sub.owner_id,
            notify_exc,
        )


async def _send_discord_notification(
    bot,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    alert_type: str = "live",
    stream: dict | None = None,
    stream_id: str = "",
    vod_offset_seconds: int | None = None,
    twitch: TwitchClient | None = None,
    parse_mode: str | None = None,
    bot_data: dict | None = None,
    job_queue=None,
    is_scheduled_repeat: bool = False,
    test_send: bool = False,
) -> bool:
    import discord_webhook as dwh
    import premium as prem
    from token_crypto import try_decrypt_secret
    from rich_template import rich_markdown_to_plain, template_uses_rich_markdown
    from twitch import template_uses_html

    await _maybe_notify_stored_template_typos(bot, db, sub)
    if template_uses_rich_markdown(text) or template_uses_rich_markdown(
        sub.message_template or ""
    ):
        text = rich_markdown_to_plain(text)

    stored = str(getattr(sub, "discord_webhook", "") or "")
    webhook_url = try_decrypt_secret(stored)
    if webhook_url is None or not dwh.normalize_webhook_url(webhook_url or ""):
        db.pause_delivery_for_subscription(sub.id)
        await _maybe_notify_discord_delivery_failure(
            bot,
            db,
            sub,
            reason="webhook missing or undecryptable",
            webhook_mask="Discord",
        )
        return False
    webhook_url = dwh.normalize_webhook_url(webhook_url) or ""
    webhook_mask = dwh.mask_webhook_url(webhook_url)

    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    use_html = (
        parse_mode == ParseMode.HTML
        if parse_mode is not None
        else template_uses_html(sub.message_template or "")
    )
    if template_uses_rich_markdown(sub.message_template or ""):
        use_html = False
    content = dwh.html_to_discord_markdown(text) if use_html else (text or "")

    bot_username = await _cached_bot_username(bot, bot_data)
    components = dwh.link_button_components(
        _discord_link_buttons(
            sub, lang, db=db, bot_username=bot_username
        )
    )

    # Media: public URL → embed; bytes / Telegram file_id → multipart.
    embeds: list[dict[str, Any]] | None = None
    file_bytes: bytes | None = None
    filename = "media.bin"
    image_photo = await asyncio.to_thread(
        resolve_sub_image_photo, sub, stream, twitch
    )
    photo_bytes: bytes | None = None
    animation_bytes: bytes | None = None
    video_bytes: bytes | None = None
    if is_ai_game_cover_image(sub.image_file_id):
        import bothub as bothub_mod

        try:
            photo_bytes = await asyncio.to_thread(
                bothub_mod.generate_alert_cover_bytes,
                stream=stream,
                twitch=twitch,
                lang=lang,
                db=db,
            )
        except Exception:
            logger.exception("AI cover failed for Discord sub %s", sub.id)
    if is_stream_capture_preview_image(sub.image_file_id):
        from handlers.stream_preview import (
            build_preview_placeholder_mp4,
            build_stream_video_mp4,
            preview_login_from_stream,
        )
        from stream_capture import peek_shared_preview

        login = preview_login_from_stream(stream, sub)
        uid = str((stream or {}).get("user_id") or sub.twitch_user_id or "").strip()
        captured = peek_shared_preview(uid) if uid else None
        if captured is None and login and uid and alert_type != "end":
            placeholder = await asyncio.to_thread(
                build_preview_placeholder_mp4, stream
            )
            if placeholder:
                if is_stream_file_video_preview_image(sub.image_file_id):
                    video_bytes = placeholder
                else:
                    animation_bytes = placeholder
        if (
            captured is None
            and not animation_bytes
            and not video_bytes
            and login
            and uid
            and alert_type != "end"
        ):
            captured = await asyncio.to_thread(
                build_stream_video_mp4, login=login, twitch_user_id=uid
            )
        if captured is not None:
            if is_stream_file_video_preview_image(sub.image_file_id):
                video_bytes = captured.data
            else:
                animation_bytes = captured.data
            from stream_capture import forget_and_unlink

            forget_and_unlink(captured.path)

    if (
        is_game_cover_image(sub.image_file_id)
        and not photo_bytes
        and not animation_bytes
        and not video_bytes
        and not image_photo
    ):
        photo_bytes = await asyncio.to_thread(game_cover_fallback_photo_bytes)
        if photo_bytes:
            logger.warning(
                "game_cover unresolved for Discord sub %s; using fallback placeholder",
                sub.id,
            )
    if photo_bytes:
        file_bytes = photo_bytes
        filename = "cover.jpg"
    elif animation_bytes:
        file_bytes = animation_bytes
        filename = "preview.gif"
    elif video_bytes:
        file_bytes = video_bytes
        filename = "preview.mp4"
    elif isinstance(image_photo, str) and image_photo.startswith(
        ("http://", "https://")
    ):
        embeds = [{"image": {"url": image_photo}}]
    elif image_photo:
        try:
            tg_file = await bot.get_file(image_photo)
            file_bytes = bytes(await tg_file.download_as_bytearray())
            filename = (
                "cover.gif"
                if is_custom_animation_image(sub.image_file_id)
                else "image.jpg"
            )
        except Exception:
            logger.exception(
                "Failed to download Telegram file for Discord sub %s", sub.id
            )
            file_bytes = None

    if file_bytes is not None and len(file_bytes) > dwh.MAX_FILE_BYTES:
        logger.warning(
            "Discord media too large for sub %s (%s bytes); text only",
            sub.id,
            len(file_bytes),
        )
        file_bytes = None

    if sub.delete_previous and not test_send:
        await _discord_delete_previous(db, sub, webhook_url)

    async def _post_once() -> dict[str, Any] | None:
        return await asyncio.to_thread(
            dwh.execute_webhook,
            webhook_url,
            content=content,
            embeds=embeds,
            components=components or None,
            file_bytes=file_bytes,
            filename=filename,
            wait=True,
        )

    try:
        msg = await _post_once()
    except dwh.DiscordWebhookError as exc:
        if exc.status_code == 429:
            await asyncio.sleep(1.5)
            try:
                msg = await _post_once()
            except dwh.DiscordWebhookError as retry_exc:
                if retry_exc.status_code in (401, 404):
                    db.pause_delivery_for_subscription(sub.id)
                await _maybe_notify_discord_delivery_failure(
                    bot,
                    db,
                    sub,
                    reason=str(retry_exc),
                    webhook_mask=webhook_mask,
                )
                return False
        elif exc.status_code in (401, 404):
            db.pause_delivery_for_subscription(sub.id)
            await _maybe_notify_discord_delivery_failure(
                bot,
                db,
                sub,
                reason=str(exc),
                webhook_mask=webhook_mask,
            )
            return False
        else:
            await _maybe_notify_discord_delivery_failure(
                bot,
                db,
                sub,
                reason=str(exc),
                webhook_mask=webhook_mask,
            )
            return False

    mid = None
    if isinstance(msg, dict) and msg.get("id") is not None:
        try:
            mid = int(msg["id"])
        except (TypeError, ValueError):
            mid = None
    if test_send:
        return True
    if mid is not None:
        db.set_last_message_id(sub.id, mid)

    if not is_scheduled_repeat:
        suppress_m = prem.effective_suppress_repeat_minutes(sub)
        if suppress_m > 0:
            db.set_notify_cooldown(sub.id, suppress_m)
    jq = job_queue
    if jq is None and bot_data is not None:
        jq = bot_data.get("job_queue")
    if (
        alert_type == "live"
        and not is_scheduled_repeat
        and mid is not None
        and jq is not None
    ):
        from handlers.notifications import schedule_repeat_notify_jobs

        schedule_repeat_notify_jobs(
            jq,
            db=db,
            sub=sub,
            stream_id=stream_id
            or (str(stream.get("id") or "") if stream else ""),
        )

    stream_uid = str((stream or {}).get("user_id") or "").strip()
    history_uid = (
        stream_uid if stream_uid.isdigit() else (sub.twitch_user_id or "")
    )
    history_stream_id = (
        (stream_id or "").strip()
        or (str(stream.get("id") or "") if stream else "")
    )
    try:
        db.add_alert_delivery_log(
            sub.owner_id,
            subscription_id=sub.id,
            dest_type="discord",
            chat_id=0,
            message_id=mid,
            thread_id=None,
            twitch_username=sub.twitch_username,
            alert_type=alert_type,
            twitch_user_id=history_uid,
            stream_id=history_stream_id,
        )
    except Exception:
        logger.exception(
            "Failed to record Discord alert delivery log for sub %s", sub.id
        )
    analytics.capture(
        sub.owner_id,
        "alert_sent",
        {
            "alert_type": alert_type,
            "dest_type": "discord",
            "subscription_id": sub.id,
            "twitch_username": sub.twitch_username,
        },
    )
    return True


async def _maybe_notify_outbound_webhook_delivery_failure(
    bot,
    db: Database,
    sub: Subscription,
    *,
    reason: str,
    webhook_mask: str,
) -> None:
    from handlers.subscriptions import _owner_sub_number

    if db.is_bot_blocked(sub.owner_id):
        return
    if not _delivery_fail_notice_due(sub.id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    notice = t(
        "delivery_fail_notice_webhook",
        lang,
        sub_id=_owner_sub_number(db, sub.owner_id, sub.id),
        twitch_username=sub.twitch_username,
        webhook=webhook_mask,
        reason=reason,
    )
    try:
        await bot.send_message(
            sub.owner_id,
            notice,
            reply_markup=delivery_fail_notice_keyboard(sub.id, lang),
        )
        _delivery_fail_notified[sub.id] = datetime.now(timezone.utc)
    except (BadRequest, Forbidden) as notify_exc:
        if _is_user_blocked_error(notify_exc):
            apply_user_blocked(
                db,
                sub.owner_id,
                source="delivery_fail_notice",
                properties=_block_context(sub),
            )
        logger.warning(
            "Cannot notify owner %s about webhook delivery failure: %s",
            sub.owner_id,
            notify_exc,
        )


async def _send_outbound_webhook_notification(
    bot,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    alert_type: str = "live",
    stream: dict | None = None,
    stream_id: str = "",
    vod_offset_seconds: int | None = None,
    twitch: TwitchClient | None = None,
    parse_mode: str | None = None,
    bot_data: dict | None = None,
    job_queue=None,
    is_scheduled_repeat: bool = False,
    test_send: bool = False,
) -> bool:
    """POST rendered alert JSON to dest_type=webhook."""
    import outbound_webhook as owh
    import premium as prem
    from token_crypto import try_decrypt_secret
    from twitch import template_uses_html
    from uuid import uuid4

    await _maybe_notify_stored_template_typos(bot, db, sub)

    url_stored = str(getattr(sub, "webhook_url", "") or "")
    secret_stored = str(getattr(sub, "webhook_secret", "") or "")
    webhook_url = try_decrypt_secret(url_stored)
    webhook_secret = try_decrypt_secret(secret_stored)
    if (
        not webhook_url
        or not owh.normalize_webhook_url(webhook_url)
        or not webhook_secret
        or not owh.normalize_secret(webhook_secret)
    ):
        db.pause_delivery_for_subscription(sub.id)
        await _maybe_notify_outbound_webhook_delivery_failure(
            bot,
            db,
            sub,
            reason="webhook url/secret missing or undecryptable",
            webhook_mask="Webhook",
        )
        return False
    webhook_url = owh.normalize_webhook_url(webhook_url) or ""
    webhook_mask = owh.mask_webhook_url(webhook_url)

    from rich_template import rich_markdown_to_plain, template_uses_rich_markdown

    if template_uses_rich_markdown(text) or template_uses_rich_markdown(
        sub.message_template or ""
    ):
        text = rich_markdown_to_plain(text)
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    use_html = (
        parse_mode == ParseMode.HTML
        if parse_mode is not None
        else template_uses_html(sub.message_template or "")
    )
    if template_uses_rich_markdown(sub.message_template or ""):
        use_html = False
    text_format = "html" if use_html else "plain"
    bot_username = await _cached_bot_username(bot, bot_data)
    buttons = _discord_link_buttons(
        sub, lang, db=db, bot_username=bot_username
    )

    photo_url: str | None = None
    image_photo = await asyncio.to_thread(
        resolve_sub_image_photo, sub, stream, twitch
    )
    if isinstance(image_photo, str) and image_photo.startswith(
        ("http://", "https://")
    ):
        photo_url = image_photo

    history_stream_id = (
        (stream_id or "").strip()
        or (str(stream.get("id") or "") if stream else "")
    )
    delivery_id = str(uuid4())
    payload = owh.build_payload(
        delivery_id=delivery_id,
        subscription_id=int(sub.id),
        owner_id=int(sub.owner_id),
        alert_type=alert_type,
        twitch_login=sub.twitch_username or "",
        twitch_user_id=str(sub.twitch_user_id or ""),
        stream_id=history_stream_id,
        text=text or "",
        text_format=text_format,
        photo_url=photo_url,
        buttons=buttons,
        meta={
            "vod_offset_seconds": vod_offset_seconds,
            "is_scheduled_repeat": bool(is_scheduled_repeat),
        },
    )

    async def _post_once() -> None:
        await asyncio.to_thread(
            owh.post_webhook,
            webhook_url,
            secret=webhook_secret,
            payload=payload,
        )

    try:
        await _post_once()
    except owh.OutboundWebhookError as exc:
        if exc.status_code == 429:
            await asyncio.sleep(1.5)
            try:
                await _post_once()
            except owh.OutboundWebhookError as retry_exc:
                if retry_exc.status_code in (401, 403, 404, 410):
                    db.pause_delivery_for_subscription(sub.id)
                await _maybe_notify_outbound_webhook_delivery_failure(
                    bot,
                    db,
                    sub,
                    reason=str(retry_exc),
                    webhook_mask=webhook_mask,
                )
                return False
        elif exc.status_code in (401, 403, 404, 410):
            db.pause_delivery_for_subscription(sub.id)
            await _maybe_notify_outbound_webhook_delivery_failure(
                bot,
                db,
                sub,
                reason=str(exc),
                webhook_mask=webhook_mask,
            )
            return False
        else:
            await _maybe_notify_outbound_webhook_delivery_failure(
                bot,
                db,
                sub,
                reason=str(exc),
                webhook_mask=webhook_mask,
            )
            return False

    if test_send:
        return True
    if not is_scheduled_repeat:
        suppress_m = prem.effective_suppress_repeat_minutes(sub)
        if suppress_m > 0:
            db.set_notify_cooldown(sub.id, suppress_m)
    jq = job_queue
    if jq is None and bot_data is not None:
        jq = bot_data.get("job_queue")
    if (
        alert_type == "live"
        and not is_scheduled_repeat
        and jq is not None
    ):
        from handlers.notifications import schedule_repeat_notify_jobs

        schedule_repeat_notify_jobs(
            jq,
            db=db,
            sub=sub,
            stream_id=history_stream_id,
        )

    stream_uid = str((stream or {}).get("user_id") or "").strip()
    history_uid = (
        stream_uid if stream_uid.isdigit() else (sub.twitch_user_id or "")
    )
    try:
        db.add_alert_delivery_log(
            sub.owner_id,
            subscription_id=sub.id,
            dest_type="webhook",
            chat_id=0,
            message_id=None,
            thread_id=None,
            twitch_username=sub.twitch_username,
            alert_type=alert_type,
            twitch_user_id=history_uid,
            stream_id=history_stream_id,
        )
    except Exception:
        logger.exception(
            "Failed to record webhook alert delivery log for sub %s", sub.id
        )
    analytics.capture(
        sub.owner_id,
        "alert_sent",
        {
            "alert_type": alert_type,
            "dest_type": "webhook",
            "subscription_id": sub.id,
            "twitch_username": sub.twitch_username,
            "delivery_id": delivery_id,
        },
    )
    return True


async def _maybe_notify_vk_delivery_failure(
    bot,
    db: Database,
    sub: Subscription,
    *,
    reason: str,
    paused: bool = True,
) -> None:
    from handlers.subscriptions import _owner_sub_number

    if db.is_bot_blocked(sub.owner_id):
        return
    if not _delivery_fail_notice_due(sub.id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    notice = t(
        "delivery_fail_notice_vk" if paused else "delivery_fail_notice_vk_soft",
        lang,
        sub_id=_owner_sub_number(db, sub.owner_id, sub.id),
        twitch_username=sub.twitch_username,
        reason=reason,
    )
    try:
        await bot.send_message(
            sub.owner_id,
            notice,
            reply_markup=delivery_fail_notice_keyboard(sub.id, lang),
        )
        _delivery_fail_notified[sub.id] = datetime.now(timezone.utc)
    except (BadRequest, Forbidden) as notify_exc:
        if _is_user_blocked_error(notify_exc):
            apply_user_blocked(
                db,
                sub.owner_id,
                source="delivery_fail_notice",
                properties=_block_context(sub),
            )
        logger.warning(
            "Cannot notify owner %s about VK delivery failure: %s",
            sub.owner_id,
            notify_exc,
        )


async def _send_vk_notification(
    bot,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    alert_type: str = "live",
    stream: dict | None = None,
    stream_id: str = "",
    vod_offset_seconds: int | None = None,
    twitch: TwitchClient | None = None,
    parse_mode: str | None = None,
    bot_data: dict | None = None,
    job_queue=None,
    is_scheduled_repeat: bool = False,
    test_send: bool = False,
) -> bool:
    """Publish rendered alert text on the user's VK community wall (dest_type=vk)."""
    import html as _html
    import re as _re

    import premium as prem
    import vk_api
    from token_crypto import try_decrypt_secret

    await _maybe_notify_stored_template_typos(bot, db, sub)

    if not test_send and alert_type not in ("", "live", "test"):
        # VK wall autoposting covers live-start alerts only in this version.
        logger.info(
            "Skipping non-live VK wall alert sub=%s alert_type=%s",
            sub.id,
            alert_type,
        )
        return False

    group_id = int(sub.chat_id or 0)
    token = (
        try_decrypt_secret(str(getattr(sub, "webhook_secret", "") or "")) or ""
    ).strip()
    if group_id <= 0 or not token:
        db.pause_delivery_for_subscription(sub.id)
        await _maybe_notify_vk_delivery_failure(
            bot, db, sub, reason="VK community id or token missing", paused=True
        )
        return False

    from rich_template import rich_markdown_to_plain, template_uses_rich_markdown

    if template_uses_rich_markdown(text) or template_uses_rich_markdown(
        sub.message_template or ""
    ):
        text = rich_markdown_to_plain(text)
    # VK wall posts are plain text: strip template HTML tags.
    plain = _html.unescape(_re.sub(r"<[^>]+>", "", text or ""))

    try:
        await asyncio.to_thread(vk_api.post_wall, token, group_id, plain)
    except vk_api.VkApiError as exc:
        # 5/27 = auth failed, 7/15 = no access, 100/214 = owner or wall closed.
        if exc.code in (5, 7, 15, 27, 100, 214) or exc.status_code in (401, 403):
            db.pause_delivery_for_subscription(sub.id)
            await _maybe_notify_vk_delivery_failure(
                bot, db, sub, reason=str(exc), paused=True
            )
        else:
            await _maybe_notify_vk_delivery_failure(
                bot, db, sub, reason=str(exc), paused=False
            )
        return False
    except Exception as exc:
        logger.exception("VK alert delivery failed for sub %s", sub.id)
        await _maybe_notify_vk_delivery_failure(
            bot, db, sub, reason=str(exc), paused=False
        )
        return False

    if test_send:
        return True
    if not is_scheduled_repeat:
        suppress_m = prem.effective_suppress_repeat_minutes(sub)
        if suppress_m > 0:
            db.set_notify_cooldown(sub.id, suppress_m)
    jq = job_queue
    if jq is None and bot_data is not None:
        jq = bot_data.get("job_queue")
    if (
        alert_type == "live"
        and not is_scheduled_repeat
        and jq is not None
    ):
        from handlers.notifications import schedule_repeat_notify_jobs

        schedule_repeat_notify_jobs(
            jq,
            db=db,
            sub=sub,
            stream_id=stream_id,
        )

    history_stream_id = (
        (stream_id or "").strip()
        or (str(stream.get("id") or "") if stream else "")
    )
    stream_uid = str((stream or {}).get("user_id") or "").strip()
    history_uid = (
        stream_uid if stream_uid.isdigit() else (sub.twitch_user_id or "")
    )
    try:
        db.add_alert_delivery_log(
            sub.owner_id,
            subscription_id=sub.id,
            dest_type="vk",
            chat_id=group_id,
            message_id=None,
            thread_id=None,
            twitch_username=sub.twitch_username,
            alert_type=alert_type,
            twitch_user_id=history_uid,
            stream_id=history_stream_id,
        )
    except Exception:
        logger.exception(
            "Failed to record VK alert delivery log for sub %s", sub.id
        )
    analytics.capture(
        sub.owner_id,
        "alert_sent",
        {
            "alert_type": alert_type,
            "dest_type": "vk",
            "subscription_id": sub.id,
            "twitch_username": sub.twitch_username,
        },
    )
    return True


async def _maybe_notify_max_delivery_failure(
    bot,
    db: Database,
    sub: Subscription,
    *,
    reason: str,
    paused: bool = True,
) -> None:
    from handlers.subscriptions import _owner_sub_number

    if db.is_bot_blocked(sub.owner_id):
        return
    if not _delivery_fail_notice_due(sub.id):
        return
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    notice = t(
        "delivery_fail_notice_max" if paused else "delivery_fail_notice_max_soft",
        lang,
        sub_id=_owner_sub_number(db, sub.owner_id, sub.id),
        twitch_username=sub.twitch_username,
        reason=reason,
    )
    try:
        await bot.send_message(
            sub.owner_id,
            notice,
            reply_markup=delivery_fail_notice_keyboard(sub.id, lang),
        )
        _delivery_fail_notified[sub.id] = datetime.now(timezone.utc)
    except (BadRequest, Forbidden) as notify_exc:
        if _is_user_blocked_error(notify_exc):
            apply_user_blocked(
                db,
                sub.owner_id,
                source="delivery_fail_notice",
                properties=_block_context(sub),
            )
        logger.warning(
            "Cannot notify owner %s about Max delivery failure: %s",
            sub.owner_id,
            notify_exc,
        )


async def _send_max_notification(
    bot,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    alert_type: str = "live",
    stream: dict | None = None,
    stream_id: str = "",
    vod_offset_seconds: int | None = None,
    twitch: TwitchClient | None = None,
    parse_mode: str | None = None,
    bot_data: dict | None = None,
    job_queue=None,
    is_scheduled_repeat: bool = False,
    test_send: bool = False,
) -> bool:
    """Send rendered alert directly to Max DM/group/channel (dest_type=max)."""
    import max_api
    import max_bot
    import outbound_webhook as owh
    import premium as prem
    from token_crypto import try_decrypt_secret
    from twitch import template_uses_html
    from uuid import uuid4

    await _maybe_notify_stored_template_typos(bot, db, sub)

    peer = int(sub.chat_id or 0)
    public_raw = str(getattr(sub, "webhook_url", "") or "").strip()
    public_id = try_decrypt_secret(public_raw) if public_raw else ""
    if not public_id:
        public_id = public_raw
    dest = (
        db.get_max_destination_by_public_id(public_id) if public_id else None
    )
    if dest is None or not dest.enabled:
        # Legacy: chat_id alone as Max DM user_id.
        if peer <= 0:
            db.pause_delivery_for_subscription(sub.id)
            await _maybe_notify_max_delivery_failure(
                bot, db, sub, reason="max destination missing"
            )
            return False

        class _LegacyDm:
            kind = "dm"
            max_user_id = peer
            chat_id = None

        dest = _LegacyDm()

    from rich_template import rich_markdown_to_plain, template_uses_rich_markdown

    if template_uses_rich_markdown(text) or template_uses_rich_markdown(
        sub.message_template or ""
    ):
        text = rich_markdown_to_plain(text)
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    use_html = (
        parse_mode == ParseMode.HTML
        if parse_mode is not None
        else template_uses_html(sub.message_template or "")
    )
    if template_uses_rich_markdown(sub.message_template or ""):
        use_html = False
    text_format = "html" if use_html else "plain"
    bot_username = await _cached_bot_username(bot, bot_data)
    buttons = _discord_link_buttons(
        sub, lang, db=db, bot_username=bot_username
    )

    photo_url: str | None = None
    image_photo = await asyncio.to_thread(
        resolve_sub_image_photo, sub, stream, twitch
    )
    if isinstance(image_photo, str) and image_photo.startswith(
        ("http://", "https://")
    ):
        photo_url = image_photo

    history_stream_id = (
        (stream_id or "").strip()
        or (str(stream.get("id") or "") if stream else "")
    )
    delivery_id = str(uuid4())
    payload = owh.build_payload(
        delivery_id=delivery_id,
        subscription_id=int(sub.id),
        owner_id=int(sub.owner_id),
        alert_type=alert_type,
        twitch_login=sub.twitch_username or "",
        twitch_user_id=str(sub.twitch_user_id or ""),
        stream_id=history_stream_id,
        text=text or "",
        text_format=text_format,
        photo_url=photo_url,
        buttons=buttons,
        meta={
            "vod_offset_seconds": vod_offset_seconds,
            "is_scheduled_repeat": bool(is_scheduled_repeat),
        },
    )

    try:
        media_dropped = await asyncio.to_thread(
            max_bot.deliver_alert_to_destination, dest, payload
        )
    except max_api.MaxApiError as exc:
        # Image-upload failures must not pause (Max URL fetcher is flaky).
        soft_media = max_api.is_image_upload_error(exc)
        if exc.status_code in (401, 403, 404, 410) and not soft_media:
            db.pause_delivery_for_subscription(sub.id)
            await _maybe_notify_max_delivery_failure(
                bot, db, sub, reason=str(exc), paused=True
            )
        elif soft_media:
            # Fallback inside max_bot should normally succeed; if not, soft notice.
            logger.warning(
                "Max image upload failed for sub %s after fallback: %s",
                sub.id,
                exc,
            )
            await _maybe_notify_max_delivery_failure(
                bot, db, sub, reason=str(exc), paused=False
            )
        else:
            await _maybe_notify_max_delivery_failure(
                bot, db, sub, reason=str(exc), paused=False
            )
        return False
    except Exception as exc:
        logger.exception("Max alert delivery failed for sub %s", sub.id)
        await _maybe_notify_max_delivery_failure(
            bot, db, sub, reason=str(exc), paused=False
        )
        return False

    if media_dropped:
        # Alert delivered as text; Max CDN/upload flake — no owner DM spam.
        logger.info(
            "Max alert for sub %s sent without image after upload failure",
            sub.id,
        )

    if test_send:
        return True
    if not is_scheduled_repeat:
        suppress_m = prem.effective_suppress_repeat_minutes(sub)
        if suppress_m > 0:
            db.set_notify_cooldown(sub.id, suppress_m)
    jq = job_queue
    if jq is None and bot_data is not None:
        jq = bot_data.get("job_queue")
    if (
        alert_type == "live"
        and not is_scheduled_repeat
        and jq is not None
    ):
        from handlers.notifications import schedule_repeat_notify_jobs

        schedule_repeat_notify_jobs(
            jq,
            db=db,
            sub=sub,
            stream_id=history_stream_id,
        )

    stream_uid = str((stream or {}).get("user_id") or "").strip()
    history_uid = (
        stream_uid if stream_uid.isdigit() else (sub.twitch_user_id or "")
    )
    log_chat = peer
    try:
        uid, cid = max_bot.peer_ids_for_destination(dest)
        log_chat = int(uid or cid or peer)
    except Exception:
        log_chat = peer
    try:
        db.add_alert_delivery_log(
            sub.owner_id,
            subscription_id=sub.id,
            dest_type="max",
            chat_id=log_chat,
            message_id=None,
            thread_id=None,
            twitch_username=sub.twitch_username,
            alert_type=alert_type,
            twitch_user_id=history_uid,
            stream_id=history_stream_id,
        )
    except Exception:
        logger.exception(
            "Failed to record Max alert delivery log for sub %s", sub.id
        )
    analytics.capture(
        sub.owner_id,
        "alert_sent",
        {
            "alert_type": alert_type,
            "dest_type": "max",
            "subscription_id": sub.id,
            "twitch_username": sub.twitch_username,
            "delivery_id": delivery_id,
        },
    )
    return True


def _delivery_log_extra(
    sub: Subscription,
    *,
    alert_type: str,
    outcome: str,
    stream_id: str = "",
    duration_ms: int | None = None,
) -> dict[str, Any]:
    """Identify one alert delivery attempt in the JSON log line."""
    extra: dict[str, Any] = {
        "sub_id": sub.id,
        "user_id": sub.owner_id,
        "chat_id": sub.chat_id,
        "dest_type": sub.dest_type,
        "alert_type": alert_type,
        "outcome": outcome,
    }
    if stream_id:
        extra["stream_id"] = stream_id
    if duration_ms is not None:
        extra["duration_ms"] = duration_ms
    return extra


def _notification_stream_id(**kwargs) -> str:
    stream_id = str(kwargs.get("stream_id") or "").strip()
    if stream_id:
        return stream_id
    stream = kwargs.get("stream")
    if isinstance(stream, dict):
        return str(stream.get("id") or "").strip()
    return ""


def _enqueue_transport_retry_for_sub(
    db: Database,
    sub: Subscription,
    *,
    alert_type: str,
    stream_id: str,
    kwargs: dict,
) -> None:
    from handlers.notifications import enqueue_transport_alert_retry

    bot_data = kwargs.get("bot_data")
    job_queue = kwargs.get("job_queue")
    if job_queue is None and isinstance(bot_data, dict):
        job_queue = bot_data.get("job_queue")
    stream = kwargs.get("stream") if isinstance(kwargs.get("stream"), dict) else None
    vod = kwargs.get("vod_offset_seconds")
    enqueue_transport_alert_retry(
        db,
        job_queue,
        sub_id=sub.id,
        alert_type=alert_type,
        stream_id=stream_id,
        stream=stream,
        vod_offset_seconds=int(vod) if vod is not None else None,
    )


async def _send_notification(
    bot,
    db: Database,
    sub: Subscription,
    text: str,
    *args,
    **kwargs,
) -> bool:
    """Deliver one alert; a Telegram transport error stays that destination's failure.

    ``check_streams`` calls this once per subscription with no ``try`` of its own,
    so an unreachable chat must come back as ``False`` instead of ending the tick.

    When the Telegram circuit is open, the send is deferred via pending_alert_jobs
    instead of calling the API. After a transport TimedOut/ConnectError the alert
    is also enqueued (rare duplicate possible if Telegram accepted the first try).

    ``test_send=True`` delivers with configured media/template but skips delete/pin,
    history, cooldown, and repeat side effects (setup test button).
    """
    import telegram_circuit

    alert_type = str(kwargs.get("alert_type") or "live")
    stream_id = _notification_stream_id(**kwargs)
    test_send = bool(kwargs.get("test_send"))
    # «Ручной шаблон»: ask once before the stream starts. The reply stays
    # active for the rest of that stream; later sends reuse it.
    if not kwargs.get("manual_resume"):
        from handlers.manual_alerts import (
            active_manual_template,
            manual_alert_applies,
            manual_alert_should_ask,
            request_manual_alert_text,
        )
        from twitch import template_uses_html as _manual_html

        if manual_alert_applies(sub, alert_type) and sub.destination_ready():
            saved = "" if test_send else active_manual_template(sub, stream_id)
            if saved:
                if kwargs.get("parse_mode") is None:
                    kwargs["parse_mode"] = (
                        ParseMode.HTML if _manual_html(saved) else ""
                    )
                saved_sid = str(
                    getattr(sub, "manual_alert_stream_id", "") or ""
                ).strip()
                if stream_id and not saved_sid:
                    db.save_manual_alert_text(
                        sub.id, sub.owner_id, saved, stream_id
                    )
            elif manual_alert_should_ask(
                sub,
                alert_type,
                is_repeat=bool(kwargs.get("is_scheduled_repeat")),
            ) or test_send:
                await request_manual_alert_text(
                    bot,
                    db,
                    sub,
                    alert_type,
                    is_test=test_send,
                    event_key=stream_id,
                    stream=kwargs.get("stream"),
                )
                return False
            else:
                return False
    # Discord / webhook / Max / VK destinations do not use the Telegram circuit.
    dest = getattr(sub, "dest_type", "") or ""
    if (
        not test_send
        and dest not in ("discord", "webhook", "max", "vk")
        and not telegram_circuit.allow_send()
    ):
        _enqueue_transport_retry_for_sub(
            db, sub, alert_type=alert_type, stream_id=stream_id, kwargs=kwargs
        )
        logger.info(
            "Deferred alert to %s — Telegram circuit open",
            sub.chat_id,
            extra=_delivery_log_extra(
                sub,
                alert_type=alert_type,
                outcome="deferred",
                stream_id=stream_id,
            ),
        )
        metrics.record_alert_delivery(
            alert_type=alert_type, dest_type=sub.dest_type, outcome="deferred"
        )
        return False

    started = time.monotonic()
    try:
        import premium as prem

        lang = None
        try:
            lang = db.get_user_locale(sub.owner_id)
        except Exception:
            lang = None
        labeled = prem.append_premium_label_mark(
            text,
            db,
            sub.owner_id,
            getattr(sub, "dest_type", "") or "",
            lang=lang,
        )
        return await _send_notification_inner(
            bot, db, sub, labeled, *args, **kwargs
        )
    except NetworkError as exc:
        # BadRequest subclasses NetworkError in PTB — leave that path to the inner
        # handler (unreachable / typo / parse). TimedOut stays here as transport.
        if isinstance(exc, BadRequest):
            raise
        if (
            not test_send
            and dest not in ("discord", "webhook", "max", "vk")
            and telegram_circuit.is_transport_failure(exc)
        ):
            _enqueue_transport_retry_for_sub(
                db, sub, alert_type=alert_type, stream_id=stream_id, kwargs=kwargs
            )
        logger.warning(
            "Cannot reach %s: %s",
            sub.chat_id,
            exc,
            extra=_delivery_log_extra(
                sub,
                alert_type=alert_type,
                outcome="failed",
                stream_id=stream_id,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        metrics.record_alert_delivery(
            alert_type=alert_type, dest_type=sub.dest_type, outcome="failed"
        )
        return False


async def _send_notification_inner(
    bot,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    alert_type: str = "live",
    stream: dict | None = None,
    stream_id: str = "",
    vod_offset_seconds: int | None = None,
    twitch: TwitchClient | None = None,
    parse_mode: str | None = None,
    bot_data: dict | None = None,
    job_queue=None,
    is_scheduled_repeat: bool = False,
    test_send: bool = False,
    manual_resume: bool = False,
    manual_image_file_id: str | None = None,
) -> bool:
    import premium as prem

    started = time.monotonic()
    if manual_image_file_id:
        # The image that came with the hand-written alert replaces the cover
        # for this single send.
        from dataclasses import replace

        sub = replace(sub, image_file_id=manual_image_file_id, image_position="before")
    if manual_resume and parse_mode is None:
        from twitch import template_uses_html as _manual_html

        # Hand-written text can differ from the stored template. Callers that
        # already know the mode pass it; this covers a resume that omitted it.
        parse_mode = ParseMode.HTML if _manual_html(text) else ""
    # Strip unentitled advanced_mode options for this send (settings stay in DB).
    sub = prem.subscription_for_delivery(db, sub)
    if not test_send and _user_notifications_paused(db, sub.owner_id):
        return True
    if not sub.destination_ready():
        return True
    if sub.dest_type == "discord":
        ok = await _send_discord_notification(
            bot,
            db,
            sub,
            text,
            alert_type=alert_type,
            stream=stream,
            stream_id=stream_id,
            vod_offset_seconds=vod_offset_seconds,
            twitch=twitch,
            parse_mode=parse_mode,
            bot_data=bot_data,
            job_queue=job_queue,
            is_scheduled_repeat=is_scheduled_repeat,
            test_send=test_send,
        )
        metrics.record_alert_delivery(
            alert_type=alert_type,
            dest_type="discord",
            outcome="sent" if ok else "failed",
        )
        return ok
    if sub.dest_type == "webhook":
        ok = await _send_outbound_webhook_notification(
            bot,
            db,
            sub,
            text,
            alert_type=alert_type,
            stream=stream,
            stream_id=stream_id,
            vod_offset_seconds=vod_offset_seconds,
            twitch=twitch,
            parse_mode=parse_mode,
            bot_data=bot_data,
            job_queue=job_queue,
            is_scheduled_repeat=is_scheduled_repeat,
            test_send=test_send,
        )
        metrics.record_alert_delivery(
            alert_type=alert_type,
            dest_type="webhook",
            outcome="sent" if ok else "failed",
        )
        return ok
    if sub.dest_type == "max":
        ok = await _send_max_notification(
            bot,
            db,
            sub,
            text,
            alert_type=alert_type,
            stream=stream,
            stream_id=stream_id,
            vod_offset_seconds=vod_offset_seconds,
            twitch=twitch,
            parse_mode=parse_mode,
            bot_data=bot_data,
            job_queue=job_queue,
            is_scheduled_repeat=is_scheduled_repeat,
            test_send=test_send,
        )
        metrics.record_alert_delivery(
            alert_type=alert_type,
            dest_type="max",
            outcome="sent" if ok else "failed",
        )
        return ok
    if sub.dest_type == "vk":
        ok = await _send_vk_notification(
            bot,
            db,
            sub,
            text,
            alert_type=alert_type,
            stream=stream,
            stream_id=stream_id,
            vod_offset_seconds=vod_offset_seconds,
            twitch=twitch,
            parse_mode=parse_mode,
            bot_data=bot_data,
            job_queue=job_queue,
            is_scheduled_repeat=is_scheduled_repeat,
            test_send=test_send,
        )
        metrics.record_alert_delivery(
            alert_type=alert_type,
            dest_type="vk",
            outcome="sent" if ok else "failed",
        )
        return ok
    if sub.dest_type == "dm" and db.is_bot_blocked(sub.chat_id):
        metrics.record_alert_delivery(
            alert_type=alert_type, dest_type=sub.dest_type, outcome="blocked"
        )
        return True
    if db.is_chat_unreachable(sub.chat_id):
        metrics.record_alert_delivery(
            alert_type=alert_type, dest_type=sub.dest_type, outcome="blocked"
        )
        return True

    from dm_topics import resolve_alert_thread_id

    thread_id = await resolve_alert_thread_id(bot, db, sub, alert_type)
    # Overlap block: skip new alerts while previous message for this sub still exists.
    # Scheduled repeats use block_repeat_when_last instead (checked by the job).
    if (
        not test_send
        and not is_scheduled_repeat
        and sub.dest_type != "dm"
        and bool(getattr(sub, "block_overlap", False))
        and getattr(sub, "last_message_id", None)
    ):
        bot_username = await _cached_bot_username(bot, bot_data)
        exists = await _probe_alert_message_exists(
            bot, db, sub, bot_username=bot_username
        )
        if exists:
            logger.info(
                "Skip alert sub=%s: overlap block, message %s still present",
                sub.id,
                sub.last_message_id,
                extra=_delivery_log_extra(
                    sub,
                    alert_type=alert_type,
                    outcome="skipped_overlap",
                    stream_id=stream_id,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            return False
        db.set_last_message_id(sub.id, None)
    await _maybe_notify_stored_template_typos(bot, db, sub)
    live_edit_target = None
    skip_delete_ids: set[int] = set()
    if (
        alert_type == "end"
        and not test_send
        and bool(getattr(sub, "end_edit_live_alert", False))
    ):
        from end_alert_update import (
            find_live_alert_for_end_edit,
            live_alert_message_ids,
        )

        live_edit_target = find_live_alert_for_end_edit(db, sub, stream_id)
        if live_edit_target is not None:
            skip_delete_ids = live_alert_message_ids(live_edit_target)
    if not test_send and sub.delete_previous and sub.dest_type != "dm":
        await _delete_previous_before_send(
            bot, db, sub, skip_message_ids=skip_delete_ids
        )

    image_photo = None
    companion_ids: list[int] = []
    image_position = _effective_image_position(sub)
    preview_off = False
    chat_markup = None
    photo_bytes: bytes | None = None
    animation_bytes: bytes | None = None
    video_bytes: bytes | None = None
    captured_preview = None
    need_preview_upgrade = False
    prefer_media_id = False
    custom_anim = False
    from rich_template import template_uses_rich_markdown
    from twitch import template_uses_html

    use_rich = template_uses_rich_markdown(text)
    if use_rich:
        alert_parse_mode = None
    elif parse_mode is None:
        alert_parse_mode = (
            ParseMode.HTML if template_uses_html(sub.message_template or "") else None
        )
    else:
        # Empty string is explicit plain mode (manual alert with no HTML).
        alert_parse_mode = parse_mode or None
    edited_in_place = False
    try:
        lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE

        async def _on_media_fallback(exc: BaseException) -> None:
            await _maybe_notify_media_fallback(bot, db, sub, exc)

        bot_username = await _cached_bot_username(bot, bot_data)
        chat_markup = _alert_chat_button_markup(
            sub, lang, db=db, bot_username=bot_username
        )
        preview_off = bool(sub.disable_link_preview) or bool(sub.image_file_id)
        image_photo = await asyncio.to_thread(
            resolve_sub_image_photo, sub, stream, twitch
        )
        if is_ai_game_cover_image(sub.image_file_id):
            import bothub as bothub_mod

            try:
                photo_bytes = await asyncio.to_thread(
                    bothub_mod.generate_alert_cover_bytes,
                    stream=stream,
                    twitch=twitch,
                    lang=lang,
                    db=db,
                )
            except bothub_mod.BotHubInsufficientCapsError:
                # already reported to PostHog from bothub.generate_cover_image
                logger.exception(
                    "AI cover CAPS insufficient for sub %s", sub.id
                )
                photo_bytes = None
            except Exception:
                logger.exception(
                    "AI cover generation failed for sub %s", sub.id
                )
                photo_bytes = None
            if not photo_bytes:
                logger.warning(
                    "AI cover unresolved for sub %s (alert_type=%s); sending text only",
                    sub.id,
                    alert_type,
                )
        if is_stream_capture_preview_image(sub.image_file_id):
            from handlers.stream_preview import (
                build_preview_placeholder_mp4,
                build_stream_video_mp4,
                preview_login_from_stream,
            )
            from stream_capture import peek_shared_preview, video_preview_ready

            login = preview_login_from_stream(stream, sub)
            uid = str(
                (stream or {}).get("user_id") or sub.twitch_user_id or ""
            ).strip()
            # Fast first-send: shared cache → thumbnail placeholder → blocking capture.
            if uid:
                captured_preview = peek_shared_preview(uid)
            # End alerts: stream is offline — peek/placeholder only, never live capture.
            if captured_preview is None and login and uid:
                placeholder = await asyncio.to_thread(
                    build_preview_placeholder_mp4, stream
                )
                if placeholder:
                    if is_stream_file_video_preview_image(sub.image_file_id):
                        video_bytes = placeholder
                    else:
                        animation_bytes = placeholder
                    need_preview_upgrade = (
                        alert_type != "end" and video_preview_ready()
                    )
            if (
                captured_preview is None
                and not animation_bytes
                and not video_bytes
                and login
                and uid
                and alert_type != "end"
            ):
                captured_preview = await asyncio.to_thread(
                    build_stream_video_mp4,
                    login=login,
                    twitch_user_id=uid,
                )
            if captured_preview:
                if is_stream_file_video_preview_image(sub.image_file_id):
                    video_bytes = captured_preview.data
                else:
                    animation_bytes = captured_preview.data
                need_preview_upgrade = False
        if (
            is_game_cover_image(sub.image_file_id)
            and not image_photo
            and not photo_bytes
            and not animation_bytes
            and not video_bytes
        ):
            photo_bytes = await asyncio.to_thread(game_cover_fallback_photo_bytes)
            if photo_bytes:
                logger.warning(
                    "game_cover unresolved for sub %s (alert_type=%s); using fallback placeholder",
                    sub.id,
                    alert_type,
                )
            else:
                logger.warning(
                    "game_cover unresolved for sub %s (alert_type=%s); fallback missing, text only",
                    sub.id,
                    alert_type,
                )
        if (
            is_dynamic_alert_image(sub.image_file_id)
            and not image_photo
            and not photo_bytes
            and not animation_bytes
            and not video_bytes
        ):
            logger.warning(
                "Dynamic image unresolved for sub %s (alert_type=%s image=%s); sending text only",
                sub.id,
                alert_type,
                sub.image_file_id,
            )
        prefer_media_id = is_dynamic_alert_image(sub.image_file_id)
        custom_anim = is_custom_animation_image(sub.image_file_id)
        if custom_anim and not image_photo:
            image_photo = telegram_media_file_id(sub.image_file_id)
        image_position = image_position_for_send(
            image_position,
            text,
            html_mode=bool(alert_parse_mode),
        )
        companion_ids.clear()
        _media_kwargs = dict(
            image_file_id=(
                None
                if (photo_bytes or animation_bytes or video_bytes)
                else (
                    sub.image_file_id if custom_anim else image_photo
                )
            ),
            image_position=image_position,
            photo_bytes=photo_bytes,
            animation_bytes=animation_bytes,
            video_bytes=video_bytes,
            disable_link_preview=preview_off,
            disable_notification=bool(getattr(sub, "disable_notification", False)),
            reply_markup=chat_markup,
            parse_mode=alert_parse_mode,
            prefer_media_message_id=prefer_media_id,
            on_media_fallback=_on_media_fallback,
            companion_ids=companion_ids,
            rich=use_rich,
        )
        msg = None
        edited_in_place = False
        if live_edit_target is not None:
            from end_alert_update import (
                send_media_kind,
                try_update_live_alert_for_end,
            )

            msg = await try_update_live_alert_for_end(
                bot,
                db,
                live_edit_target,
                text=text,
                parse_mode=alert_parse_mode,
                reply_markup=chat_markup,
                disable_preview=preview_off,
                end_kind=send_media_kind(
                    image_file_id=sub.image_file_id,
                    photo_bytes=photo_bytes,
                    animation_bytes=animation_bytes,
                    video_bytes=video_bytes,
                    image_photo=image_photo
                    if not (photo_bytes or animation_bytes or video_bytes)
                    else None,
                ),
                image_file_id=sub.image_file_id,
                image_photo=image_photo,
                photo_bytes=photo_bytes,
                animation_bytes=animation_bytes,
                video_bytes=video_bytes,
            )
            edited_in_place = msg is not None
            if msg is None and skip_delete_ids and sub.delete_previous:
                await _delete_previous_before_send(bot, db, sub)
        if msg is None:
            msg = await _deliver_alert_content(
                bot,
                chat_id=sub.chat_id,
                text=text,
                thread_id=thread_id,
                db=db,
                **_media_kwargs,
            )
    except RetryAfter as exc:
        await asyncio.sleep(float(exc.retry_after) + 0.5)
        try:
            edited_in_place = False
            msg = None
            if live_edit_target is not None:
                from end_alert_update import (
                    send_media_kind,
                    try_update_live_alert_for_end,
                )

                msg = await try_update_live_alert_for_end(
                    bot,
                    db,
                    live_edit_target,
                    text=text,
                    parse_mode=alert_parse_mode,
                    reply_markup=chat_markup,
                    disable_preview=preview_off,
                    end_kind=send_media_kind(
                        image_file_id=sub.image_file_id,
                        photo_bytes=photo_bytes,
                        animation_bytes=animation_bytes,
                        video_bytes=video_bytes,
                        image_photo=image_photo
                        if not (photo_bytes or animation_bytes or video_bytes)
                        else None,
                    ),
                    image_file_id=sub.image_file_id,
                    image_photo=image_photo,
                    photo_bytes=photo_bytes,
                    animation_bytes=animation_bytes,
                    video_bytes=video_bytes,
                )
                edited_in_place = msg is not None

            async def _on_media_fallback_retry(exc2: BaseException) -> None:
                await _maybe_notify_media_fallback(bot, db, sub, exc2)

            companion_ids.clear()
            if msg is None:
                msg = await _deliver_alert_content(
                    bot,
                    chat_id=sub.chat_id,
                    text=text,
                    thread_id=thread_id,
                    image_file_id=(
                        None
                        if (photo_bytes or animation_bytes or video_bytes)
                        else (
                            sub.image_file_id if custom_anim else image_photo
                        )
                    ),
                    image_position=image_position,
                    photo_bytes=photo_bytes,
                    animation_bytes=animation_bytes,
                    video_bytes=video_bytes,
                    disable_link_preview=preview_off,
                    disable_notification=bool(
                        getattr(sub, "disable_notification", False)
                    ),
                    reply_markup=chat_markup,
                    parse_mode=alert_parse_mode,
                    prefer_media_message_id=prefer_media_id,
                    on_media_fallback=_on_media_fallback_retry,
                    db=db,
                    companion_ids=companion_ids,
                    rich=use_rich,
                )
        except (BadRequest, Forbidden, RetryAfter) as retry_exc:
            logger.warning(
                "Cannot send to %s after RetryAfter: %s",
                sub.chat_id,
                retry_exc,
                extra=_delivery_log_extra(
                    sub,
                    alert_type=alert_type,
                    outcome="rate_limited",
                    stream_id=stream_id,
                    duration_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            _mark_destination_unreachable(db, sub, retry_exc, alert_type=alert_type)
            await _maybe_notify_delivery_failure(bot, db, sub, retry_exc)
            metrics.record_alert_delivery(
                alert_type=alert_type, dest_type=sub.dest_type, outcome="rate_limited"
            )
            # Keep captured MP4 pending until stream ends.
            return False
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot send to %s: %s",
            sub.chat_id,
            exc,
            extra=_delivery_log_extra(
                sub,
                alert_type=alert_type,
                outcome="failed",
                stream_id=stream_id,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        _mark_destination_unreachable(db, sub, exc, alert_type=alert_type)
        await _maybe_notify_delivery_failure(bot, db, sub, exc)
        metrics.record_alert_delivery(
            alert_type=alert_type, dest_type=sub.dest_type, outcome="failed"
        )
        # Keep captured MP4 pending until stream ends.
        return False

    metrics.record_alert_delivery(
        alert_type=alert_type, dest_type=sub.dest_type, outcome="sent"
    )
    logger.info(
        "Alert delivered sub=%s dest=%s",
        sub.id,
        sub.dest_type,
        extra=_delivery_log_extra(
            sub,
            alert_type=alert_type,
            outcome="sent",
            stream_id=stream_id,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )
    if captured_preview is not None:
        from stream_capture import forget_and_unlink

        forget_and_unlink(captured_preview.path)
        captured_preview = None

    if db.is_chat_unreachable(sub.chat_id):
        clear_chat_unreachable(db, sub.chat_id)
    if sub.dest_type == "dm" and db.is_bot_blocked(sub.chat_id):
        clear_user_blocked(db, sub.chat_id)
    if test_send:
        return True
    if sub.dest_type == "dm":
        from outbound_messages import note_outbound

        note_outbound(sub.owner_id, f"alert_{alert_type}")
    # Free-user KnockAds: at most once/UTC day, prefer next to live DM alerts.
    if (
        msg
        and not test_send
        and sub.dest_type == "dm"
        and alert_type == "live"
        and not is_scheduled_repeat
    ):
        try:
            from knockads import maybe_offer_after_live_alert

            await maybe_offer_after_live_alert(bot, db, sub.owner_id)
        except Exception:
            logger.debug(
                "KnockAds after live alert failed owner=%s",
                sub.owner_id,
                exc_info=True,
            )
    # Track message id for every successful send (DM + channel/group) so
    # delete_previous / same-streamer cleanup / overlap / repeats can use it;
    # also drives live preview refresh when the image is dynamic.
    track_preview = (
        bool(msg)
        and is_dynamic_alert_image(sub.image_file_id)
        and not edited_in_place
    )
    if msg:
        companion_id = companion_ids[0] if companion_ids else None
        if edited_in_place and live_edit_target is not None:
            fresh_live = db.get_subscription_by_id(int(live_edit_target.id))
            src = fresh_live or live_edit_target
            companion_id = getattr(src, "last_companion_message_id", None)
        db.set_last_message_id(
            sub.id, msg.message_id, companion_message_id=companion_id
        )
        if track_preview:
            from handlers.stream_preview import (
                mark_preview_refresh,
                schedule_preview_upgrade,
            )

            mark_preview_refresh(bot_data, sub.id)
            if need_preview_upgrade and bot_data is not None:
                schedule_preview_upgrade(
                    bot, db, twitch, sub, stream, bot_data
                )
    if (
        msg
        and getattr(sub, "pin_message", False)
        and sub.dest_type != "dm"
        and alert_type != "end"
    ):
        await _pin_after_send(bot, db, sub, msg.message_id)
    import premium as prem

    # Intentional scheduled repeats must not arm / refresh restart mute cooldown.
    if not is_scheduled_repeat:
        suppress_m = prem.effective_suppress_repeat_minutes(sub)
        if suppress_m > 0:
            db.set_notify_cooldown(sub.id, suppress_m)
    jq = job_queue
    if jq is None and bot_data is not None:
        jq = bot_data.get("job_queue")
    if (
        alert_type == "live"
        and not is_scheduled_repeat
        and msg is not None
        and jq is not None
    ):
        from handlers.notifications import schedule_repeat_notify_jobs

        schedule_repeat_notify_jobs(
            jq,
            db=db,
            sub=sub,
            stream_id=stream_id
            or (str(stream.get("id") or "") if stream else ""),
        )
    # DM inbox history is user-facing; group/channel goes to ops-only delivery log.
    stream_uid = str((stream or {}).get("user_id") or "").strip()
    history_uid = (
        stream_uid if stream_uid.isdigit() else (sub.twitch_user_id or "")
    )
    history_stream_id = (
        (stream_id or "").strip()
        or (str(stream.get("id") or "") if stream else "")
    )
    if sub.dest_type == "dm":
        try:
            db.add_alert_history(
                sub.owner_id,
                subscription_id=sub.id,
                twitch_username=sub.twitch_username,
                alert_type=alert_type,
                message_text=text,
                twitch_user_id=history_uid,
                stream_id=history_stream_id,
                vod_offset_seconds=(
                    vod_offset_seconds
                    if vod_offset_seconds is not None
                    else (
                        _vod_offset_seconds(stream)
                        if alert_type == "category"
                        else None
                    )
                ),
            )
        except Exception:
            logger.exception("Failed to record alert history for sub %s", sub.id)
    else:
        try:
            mid = getattr(msg, "message_id", None) if msg is not None else None
            db.add_alert_delivery_log(
                sub.owner_id,
                subscription_id=sub.id,
                dest_type=sub.dest_type,
                chat_id=int(sub.chat_id),
                message_id=int(mid) if mid is not None else None,
                thread_id=thread_id,
                twitch_username=sub.twitch_username,
                alert_type=alert_type,
                twitch_user_id=history_uid,
                stream_id=history_stream_id,
            )
        except Exception:
            logger.exception(
                "Failed to record alert delivery log for sub %s", sub.id
            )
    # One event per delivered alert, whatever the destination. Capturing only in
    # the DM branch dropped channel/group alerts from every alert_sent count.
    analytics.capture(
        sub.owner_id,
        "alert_sent",
        {
            "alert_type": alert_type,
            "dest_type": str(sub.dest_type or "").strip().lower() or "group",
            "subscription_id": sub.id,
            "twitch_username": sub.twitch_username,
        },
    )
    try:
        await _maybe_offer_topics_intro(bot, db, sub.owner_id)
    except Exception:
        logger.exception(
            "topics intro failed after alert sub=%s owner=%s",
            sub.id,
            sub.owner_id,
        )
    try:
        await _maybe_offer_premium_trial(bot, db, sub.owner_id)
    except Exception:
        logger.exception(
            "premium trial offer failed after alert sub=%s owner=%s",
            sub.id,
            sub.owner_id,
        )
    return True


VOD_STANDIN_KEY = "_vod_standin"


def _stream_dict_from_vod(
    vod: dict[str, Any],
    *,
    login: str,
    channel: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Map Helix VOD (+ optional channel info) into a stream-shaped payload."""
    login_key = (login or "").strip().lstrip("@")
    return {
        "id": str(vod.get("stream_id") or vod.get("id") or ""),
        "user_id": str(vod.get("user_id") or ""),
        "user_login": str(vod.get("user_login") or login_key),
        "user_name": str(vod.get("user_name") or login_key),
        "title": str(vod.get("title") or ""),
        "game_id": str((channel or {}).get("game_id") or ""),
        "game_name": str((channel or {}).get("game_name") or ""),
        "thumbnail_url": str(vod.get("thumbnail_url") or ""),
        "started_at": str(vod.get("created_at") or ""),
        "type": "live",
        "viewer_count": 0,
        # Archive stand-in: viewer_count is not a real live count.
        VOD_STANDIN_KEY: True,
    }


def _external_setup_test_stream(sub: Subscription) -> dict[str, Any] | None:
    """Live payload for a non-Twitch subscription (Kick / YouTube / TikTok / …)."""
    import stream_platforms as sp

    channel = sp.channel_from_subscription(
        stream_platform=str(getattr(sub, "stream_platform", "") or ""),
        twitch_username=str(getattr(sub, "twitch_username", "") or ""),
        twitch_user_id=str(getattr(sub, "twitch_user_id", "") or ""),
        stream_url=str(getattr(sub, "stream_url", "") or ""),
    )
    if channel is None:
        return None
    if channel.platform == "youtube":
        # Offline channels still preview from the newest past broadcast.
        return sp.youtube_stream_payload(channel, allow_past=True)
    if channel.platform == "vkplay" and sp.vkvideo_api_configured():
        # Offline channels preview the newest public stream record.
        return sp.vkplay_stream_payload(channel, allow_past=True)
    if channel.platform == "kick" and sp.kick_api_configured():
        # Official Kick API exposes the current live only.
        return sp.kick_stream_payload(channel)
    online, url = sp.external_live_state(channel)
    if not online:
        return None
    login = str(channel.label or channel.channel_id or "")
    return {
        "id": "",
        "user_login": login,
        "user_name": login,
        "title": "",
        "game_name": "",
        "url": url or str(getattr(sub, "stream_url", "") or ""),
        "type": "live",
    }


async def resolve_setup_test_stream(
    twitch: TwitchClient, sub: Subscription
) -> dict[str, Any] | None:
    """Live Helix stream, else newest archive VOD as stream-shaped dict, else None."""
    import stream_platforms as sp

    if sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=getattr(sub, "twitch_user_id", None),
    ):
        try:
            return await asyncio.to_thread(_external_setup_test_stream, sub)
        except Exception as exc:
            import multistream as ms

            if not isinstance(exc, ms.TikTokRateLimited):
                logger.exception(
                    "setup test stream lookup failed for external sub=%s uid=%s",
                    sub.id,
                    str(sub.twitch_user_id or ""),
                )
            return None
    uid = str(sub.twitch_user_id or "").strip()
    login = str(sub.twitch_username or "").strip()
    if not uid.isdigit():
        return None

    def _fetch() -> dict[str, Any] | None:
        live = twitch.get_live_streams([uid]).get(uid)
        if live:
            return dict(live)
        videos = twitch.get_videos_by_user(uid, first=1)
        if not videos:
            return None
        channel = twitch.get_channel(uid)
        return _stream_dict_from_vod(videos[0], login=login, channel=channel)

    try:
        return await asyncio.to_thread(_fetch)
    except Exception:
        logger.exception(
            "setup test stream lookup failed for sub=%s uid=%s", sub.id, uid
        )
        return None


# Streamer stream alerts (not game/drops/release/giveaway).
_STREAM_SETUP_TEST_KINDS = frozenset({"live", "end", "category", "upcoming"})


def is_stream_setup_test_kind(kind: str | None) -> bool:
    """True for live / end / category / upcoming (default empty → live)."""
    key = (kind or "live").strip().lower() or "live"
    return key in _STREAM_SETUP_TEST_KINDS


def setup_test_alert_type(sub: Subscription) -> str:
    if getattr(sub, "notify_on_category_change", False):
        return "category"
    if getattr(sub, "notify_on_end", False) and not getattr(
        sub, "notify_on_live", True
    ):
        return "end"
    if getattr(sub, "notify_on_drops", False):
        return "drops"
    if int(getattr(sub, "schedule_reminder_minutes", 0) or 0) > 0 and not getattr(
        sub, "notify_on_live", True
    ):
        return "upcoming"
    return "live"


def subscription_allows_setup_test(sub: Subscription) -> bool:
    from handlers.subscriptions import _alert_type_from_sub

    return is_stream_setup_test_kind(_alert_type_from_sub(sub))


async def _send_test(
    bot, chat_id: int, thread_id: int | None, text: str, *, db: Database | None = None
) -> BaseException | None:
    """Send a destination probe. Returns None on success, else the Telegram error."""
    kwargs: dict = {"chat_id": chat_id, "text": text}
    if thread_id:
        kwargs["message_thread_id"] = thread_id

    async def _once():
        await bot.send_message(**kwargs)

    try:
        await _run_with_closed_topic_retry(bot, chat_id, thread_id, _once)
        if db is not None:
            clear_chat_unreachable(db, chat_id)
        return None
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot send to %s: %s",
            chat_id,
            exc,
            extra={"chat_id": chat_id, "outcome": "failed", "context": "test_send"},
        )
        if db is not None and _is_chat_unreachable_error(exc):
            apply_chat_unreachable(db, chat_id)
        elif db is not None and _is_user_blocked_error(exc):
            apply_user_blocked(db, chat_id, source="test_send")
        return exc


async def purge_expired_blocked_users(context) -> None:
    db: Database = context.application.bot_data["db"]
    removed = db.purge_expired_blocked_users()
    if removed:
        logger.info("Purged %s user(s) blocked for 365+ days", removed)


async def purge_inactive_users(context) -> None:
    db: Database = context.application.bot_data["db"]
    removed = db.purge_inactive_users()
    if removed:
        logger.info("Purged %s inactive user(s) (no interaction for 365+ days)", removed)


async def purge_stale_log_tables(context) -> None:
    db: Database = context.application.bot_data["db"]
    removed = db.purge_stale_log_tables()
    if removed:
        logger.info(
            "Purged stale log rows: %s",
            ", ".join(f"{k}={v}" for k, v in sorted(removed.items())),
        )

