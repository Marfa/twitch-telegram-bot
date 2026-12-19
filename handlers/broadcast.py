from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone

from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError
from telegram.ext import Application, ContextTypes, ConversationHandler

import analytics
import metrics
from bot_helpers import (
    _BROADCAST_SEND_PAUSE,
    _can_use_admin_tools,
    _is_admin,
    _menu,
    _send_dm_html,
    _user_lang,
    is_private_chat,
    reply_chat_id,
)
from db import Database
from db.models import BROADCAST_RETENTION_DAYS, ScheduledBroadcast, _parse_utc
from handlers.background_jobs import run_leader_once
from handlers.monitoring import _is_unchanged_message_edit
from i18n import (
    DEFAULT_LOCALE,
    SCHEDULE_TZ,
    admin_other_audience_keyboard,
    admin_type_keyboard,
    admin_wizard_menu,
    all_wizard_nav_buttons,
    broadcast_feedback_keyboard,
    admin_menu_inline,
    broadcast_menu_inline,
    format_schedule_month_label,
    is_menu_button,
    manual_template_notice_keyboard,
    schedule_calendar_days_keyboard,
    schedule_keyboard,
    schedule_month_keyboard,
    scheduled_edit_keyboard,
    scheduled_list_keyboard,
    t,
)
from translate import build_translations

logger = logging.getLogger(__name__)


def _conv_states():
    """Lazy-load conversation state ints from bot (avoids circular import at load)."""
    from bot import (
        ADMIN_MSG_AUDIENCE,
        ADMIN_MSG_IDS,
        ADMIN_MSG_SCHEDULE,
        ADMIN_MSG_TEXT,
        ADMIN_MSG_TYPE,
        ADMIN_SB_EDIT_SCHEDULE,
        ADMIN_SB_EDIT_TEXT,
        _set_wizard_back,
    )

    return {
        "ADMIN_MSG_TYPE": ADMIN_MSG_TYPE,
        "ADMIN_MSG_TEXT": ADMIN_MSG_TEXT,
        "ADMIN_MSG_SCHEDULE": ADMIN_MSG_SCHEDULE,
        "ADMIN_MSG_AUDIENCE": ADMIN_MSG_AUDIENCE,
        "ADMIN_MSG_IDS": ADMIN_MSG_IDS,
        "ADMIN_SB_EDIT_TEXT": ADMIN_SB_EDIT_TEXT,
        "ADMIN_SB_EDIT_SCHEDULE": ADMIN_SB_EDIT_SCHEDULE,
        "_set_wizard_back": _set_wizard_back,
    }


def _admin_pin_enabled(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(context.user_data.get("admin_pin_message"))


def _schedule_kb(
    lang: str,
    schedule: dict,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    prefix: str = "sched",
    show_send_now: bool = True,
    msg_type: str | None = None,
) -> InlineKeyboardMarkup:
    """Schedule markup; pin checkbox only for Max channel broadcasts."""
    kind = msg_type if msg_type is not None else context.user_data.get("admin_msg_type")
    show_pin = kind == "max"
    return schedule_keyboard(
        lang,
        schedule,
        prefix=prefix,
        show_send_now=show_send_now,
        show_pin=show_pin,
        pin_message=_admin_pin_enabled(context) if show_pin else False,
    )


def _broadcast_type_label(msg_type: str, lang: str) -> str:
    if msg_type == "bot_update":
        return t("broadcast_type_bot_update", lang)
    if msg_type == "availability":
        return t("broadcast_type_availability", lang)
    if msg_type == "other":
        return t("broadcast_type_other", lang)
    if msg_type == "promo":
        return t("broadcast_type_promo", lang)
    if msg_type == "max":
        return t("broadcast_type_max", lang)
    return msg_type


def _format_scheduled_at_label(scheduled_at: str) -> str:
    dt = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SCHEDULE_TZ).strftime("%d.%m.%Y %H:%M MSK")


def _format_sent_at_label(sent_at: str) -> str:
    return _format_scheduled_at_label(sent_at)


def _utc_iso_to_schedule(scheduled_at: str) -> dict:
    dt = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(SCHEDULE_TZ)
    now = datetime.now(SCHEDULE_TZ)
    date_offset = max(0, (local.date() - now.date()).days)
    return {
        "date_offset": date_offset,
        "date_page": date_offset // 3,
        "hour": local.hour,
        "minute": local.minute,
        "show_minutes": True,
    }


def _scheduled_text_preview(text: str, limit: int = 120) -> str:
    plain = re.sub(r"<[^>]+>", "", text).strip()
    if len(plain) <= limit:
        return plain
    return plain[: limit - 1] + "…"


def _admin_sent_broadcast_message(
    db: Database, item: ScheduledBroadcast, lang: str
) -> tuple[str, InlineKeyboardMarkup]:
    when = _format_sent_at_label(item.sent_at or item.scheduled_at)
    type_label = _broadcast_type_label(item.msg_type, lang)
    header = t("sent_line", lang, id=item.id, when=when, type=type_label)
    footer = t("broadcast_footer", lang, type=type_label)
    message = f"{header}\n\n{item.text}\n\n{footer}"
    up_count, down_count = db.get_broadcast_feedback_counts(item.id)
    markup = broadcast_feedback_keyboard(item.id, up_count, down_count, lang)
    return message, markup


async def _send_admin_preview_message(
    bot, chat_id: int, message: str, *, reply_markup
) -> None:
    try:
        await bot.send_message(
            chat_id,
            message,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except BadRequest:
        await bot.send_message(chat_id, message, reply_markup=reply_markup)


async def open_broadcast_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not _can_use_admin_tools(user_id):
        return
    context.user_data.clear()
    lang = _user_lang(context, user_id)
    await context.bot.send_message(
        reply_chat_id(update),
        t("menu_broadcast", lang),
        reply_markup=broadcast_menu_inline(lang),
    )


async def on_menu_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Broadcast panel: scheduled/sent lists and back (new is a conv entry)."""
    from handlers.settings import _ack_inline_panel, _dismiss_inline_panel

    query = update.callback_query
    if not query:
        return
    await query.answer()
    user_id = query.from_user.id
    if not _can_use_admin_tools(user_id):
        return
    action = (query.data or "").split(":", 1)[-1]
    lang = _user_lang(context, user_id)
    if action == "back":
        try:
            await query.edit_message_text(
                t("menu_admin", lang),
                reply_markup=admin_menu_inline(lang),
            )
        except BadRequest:
            await _dismiss_inline_panel(query)
            from bot import open_admin_menu

            await open_admin_menu(update, context)
        return
    if action == "scheduled_broadcasts":
        await _ack_inline_panel(query)
        await admin_scheduled_list(update, context)
        return
    if action == "sent_broadcasts":
        await _ack_inline_panel(query)
        await admin_sent_list(update, context)


async def admin_broadcast_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    user_id = update.effective_user.id
    if not _can_use_admin_tools(user_id):
        return ConversationHandler.END
    context.user_data.clear()
    lang = _user_lang(context, user_id)
    await update.effective_message.reply_text(
        t("broadcast_prompt", lang),
        reply_markup=admin_type_keyboard(lang),
    )
    _set_wizard_back(context, ADMIN_MSG_TYPE)
    return ADMIN_MSG_TYPE


async def admin_select_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    query = update.callback_query
    await query.answer()
    if not _is_admin(query.from_user.id):
        return ConversationHandler.END
    lang = _user_lang(context, query.from_user.id)
    msg_type = query.data.split(":", 1)[1]
    context.user_data["admin_msg_type"] = msg_type
    context.user_data.pop("admin_recipient_ids", None)
    context.user_data["admin_pin_message"] = False
    await query.edit_message_text("✓")
    if msg_type == "other":
        await context.bot.send_message(
            query.from_user.id,
            t("broadcast_audience_prompt", lang),
            reply_markup=admin_other_audience_keyboard(lang),
        )
        _set_wizard_back(context, ADMIN_MSG_AUDIENCE)
        return ADMIN_MSG_AUDIENCE
    await context.bot.send_message(
        query.from_user.id,
        t("broadcast_text_prompt", lang),
        reply_markup=admin_wizard_menu(lang),
    )
    _set_wizard_back(context, ADMIN_MSG_TEXT)
    return ADMIN_MSG_TEXT


async def admin_audience_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    query = update.callback_query
    await query.answer()
    if not _is_admin(query.from_user.id):
        return ConversationHandler.END
    lang = _user_lang(context, query.from_user.id)
    action = query.data.split(":", 1)[1]
    await query.edit_message_text("✓")
    if action == "ids":
        context.user_data.pop("admin_recipient_ids", None)
        await context.bot.send_message(
            query.from_user.id,
            t("broadcast_ids_prompt", lang),
            reply_markup=admin_wizard_menu(lang),
        )
        _set_wizard_back(context, ADMIN_MSG_IDS)
        return ADMIN_MSG_IDS
    context.user_data.pop("admin_recipient_ids", None)
    await context.bot.send_message(
        query.from_user.id,
        t("broadcast_text_prompt", lang),
        reply_markup=admin_wizard_menu(lang),
    )
    _set_wizard_back(context, ADMIN_MSG_TEXT)
    return ADMIN_MSG_TEXT


def _parse_broadcast_recipient_ids(raw: str) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for part in (raw or "").replace(";", ",").split(","):
        token = part.strip()
        if not token or not token.isdigit():
            continue
        uid = int(token)
        if uid <= 0 or uid in seen:
            continue
        seen.add(uid)
        ids.append(uid)
    return ids


def _dump_broadcast_recipient_ids(ids: object) -> str:
    if not isinstance(ids, (list, tuple)):
        return ""
    out: list[str] = []
    seen: set[int] = set()
    for item in ids:
        try:
            uid = int(item)
        except (TypeError, ValueError):
            continue
        if uid <= 0 or uid in seen:
            continue
        seen.add(uid)
        out.append(str(uid))
    return ",".join(out)


async def admin_receive_ids(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    user_id = update.effective_user.id
    if not _is_admin(user_id):
        return ConversationHandler.END
    lang = _user_lang(context, user_id)
    plain = (update.effective_message.text or "").strip()
    if is_menu_button(plain):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return ADMIN_MSG_IDS
    ids = _parse_broadcast_recipient_ids(plain)
    if not ids:
        await update.effective_message.reply_text(t("broadcast_ids_invalid", lang))
        return ADMIN_MSG_IDS
    context.user_data["admin_recipient_ids"] = ids
    await update.effective_message.reply_text(
        t("broadcast_text_prompt", lang),
        reply_markup=admin_wizard_menu(lang),
    )
    _set_wizard_back(context, ADMIN_MSG_TEXT)
    return ADMIN_MSG_TEXT


async def admin_receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    user_id = update.effective_user.id
    if not _is_admin(user_id):
        return ConversationHandler.END
    lang = _user_lang(context, user_id)
    msg = update.effective_message
    plain = (msg.text or "").strip()
    if is_menu_button(plain):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return ADMIN_MSG_TEXT
    if not plain:
        await update.effective_message.reply_text(t("broadcast_empty", lang))
        return ADMIN_MSG_TEXT

    # Keep Telegram client formatting (bold/italic/links/…) as HTML for send.
    text = (msg.text_html or plain).strip()
    context.user_data["admin_msg_text"] = text
    context.user_data.setdefault("admin_pin_message", False)
    db: Database = context.application.bot_data["db"]
    hour, minute = db.get_saved_schedule(user_id)
    schedule = {
        "date_offset": 0,
        "date_page": 0,
        "hour": hour,
        "minute": minute,
        "show_minutes": minute is not None,
    }
    context.user_data["schedule"] = schedule
    await update.effective_message.reply_text(
        t("schedule_title", lang),
        reply_markup=_schedule_kb(lang, schedule, context),
    )
    _set_wizard_back(context, ADMIN_MSG_SCHEDULE)
    return ADMIN_MSG_SCHEDULE


def _schedule_to_utc_iso(schedule: dict) -> str:
    now = datetime.now(SCHEDULE_TZ)
    d = now.date() + timedelta(days=int(schedule.get("date_offset", 0)))
    hour = int(schedule.get("hour", 0))
    minute = int(schedule.get("minute", 0))
    local_dt = datetime(d.year, d.month, d.day, hour, minute, tzinfo=SCHEDULE_TZ)
    return local_dt.astimezone(timezone.utc).isoformat()


def _calendar_message(
    data: str,
    *,
    prefix: str,
    lang: str,
    schedule: dict,
    time_title: str,
    show_send_now: bool,
    show_pin: bool = False,
    pin_message: bool = False,
) -> tuple[str, object] | None:
    """Return (text, markup) for calendar navigation callbacks, else None."""
    if data == f"{prefix}:calendar":
        return t("schedule_pick_month", lang), schedule_month_keyboard(
            lang, prefix=prefix
        )
    if data == f"{prefix}:time":
        return time_title, schedule_keyboard(
            lang,
            schedule,
            prefix=prefix,
            show_send_now=show_send_now,
            show_pin=show_pin,
            pin_message=pin_message,
        )
    if data.startswith(f"{prefix}:month:"):
        raw = data.split(":", 2)[2]
        try:
            year_s, month_s = raw.split("-", 1)
            year, month = int(year_s), int(month_s)
        except ValueError:
            return None
        if not (1 <= month <= 12):
            return None
        month_label = format_schedule_month_label(year, month, lang)
        return (
            t("schedule_pick_day", lang, month=month_label),
            schedule_calendar_days_keyboard(
                lang, year, month, schedule, prefix=prefix
            ),
        )
    return None


def _default_broadcast_utc_offset() -> int:
    return int(SCHEDULE_TZ.utcoffset(None).total_seconds() // 60)


def _schedule_wall_clock(scheduled_at: str) -> tuple[date, int, int]:
    dt = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(SCHEDULE_TZ)
    return local.date(), local.hour, local.minute


def _utc_due_for_offset(
    day: date, hour: int, minute: int, utc_offset_minutes: int
) -> datetime:
    local_tz = timezone(timedelta(minutes=int(utc_offset_minutes)))
    local_dt = datetime(day.year, day.month, day.day, hour, minute, tzinfo=local_tz)
    return local_dt.astimezone(timezone.utc)


def _user_has_any_premium(db: Database, user_id: int) -> bool:
    """Full plan, à la carte, or active channel advertising."""
    import premium as prem

    if prem.get_status(db, user_id).is_premium:
        return True
    return bool(db.list_premium_channels_for_owner(user_id))


def _broadcast_recipient_ids(
    db: Database,
    msg_type: str,
    recipient_ids: list[int] | None,
) -> list[int]:
    if msg_type == "max":
        return []
    if recipient_ids is not None:
        return list(recipient_ids)
    if msg_type == "bot_update":
        return db.get_bot_update_recipients()
    if msg_type == "availability":
        return db.get_availability_recipients()
    if msg_type == "other":
        return db.get_other_recipients()
    if msg_type == "promo":
        return [
            uid
            for uid in db.get_promo_recipients()
            if not _user_has_any_premium(db, uid)
        ]
    return db.get_notify_user_ids()


def _broadcast_offset_groups(
    db: Database, user_ids: list[int]
) -> dict[int, list[int]]:
    default_off = _default_broadcast_utc_offset()
    offsets = db.get_schedule_utc_offsets_for_users(user_ids)
    groups: dict[int, list[int]] = {}
    for uid in user_ids:
        off = offsets.get(uid)
        key = int(off) if off is not None else default_off
        groups.setdefault(key, []).append(uid)
    return groups


def _broadcast_waves(db: Database, item) -> list[tuple[int, datetime]]:
    # Official Max channel: one post at the scheduled UTC instant (no TZ waves).
    if getattr(item, "msg_type", "") == "max":
        due = datetime.fromisoformat(
            str(item.scheduled_at).replace("Z", "+00:00")
        )
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        return [(0, due)]
    user_ids = _broadcast_recipient_ids(
        db, item.msg_type, _parse_broadcast_recipient_ids(item.recipient_ids or "") or None
    )
    user_ids = [uid for uid in user_ids if not db.is_bot_blocked(uid)]
    day, hour, minute = _schedule_wall_clock(item.scheduled_at)
    waves: dict[int, datetime] = {}
    for offset in _broadcast_offset_groups(db, user_ids):
        waves[offset] = _utc_due_for_offset(day, hour, minute, offset)
    return sorted(waves.items(), key=lambda pair: pair[1])


def _broadcast_job_name(broadcast_id: int) -> str:
    return f"broadcast_{broadcast_id}"


def _broadcast_offset_job_name(broadcast_id: int, utc_offset_minutes: int) -> str:
    return f"broadcast_{broadcast_id}_tz_{int(utc_offset_minutes)}"


def _broadcast_run_once(job_queue, callback, *, when: float, data: dict, name: str) -> None:
    """One-shot broadcast job with stable id + misfire grace (survives short stalls)."""
    delay = max(0.0, float(when))
    run_leader_once(
        job_queue,
        callback,
        when=delay,
        data=data,
        name=name,
        job_kwargs={
            "id": name,
            "replace_existing": True,
            "misfire_grace_time": max(120, int(delay) + 60),
            "coalesce": True,
        },
    )


def _cancel_broadcast_job(job_queue, broadcast_id: int) -> None:
    for job in job_queue.get_jobs_by_name(_broadcast_job_name(broadcast_id)):
        job.schedule_removal()


def _cancel_broadcast_jobs(job_queue, db: Database, broadcast_id: int) -> None:
    _cancel_broadcast_job(job_queue, broadcast_id)
    for job in job_queue.get_jobs_by_name(f"broadcast_{broadcast_id}_empty"):
        job.schedule_removal()
    item = db.get_scheduled_broadcast(broadcast_id)
    if not item:
        return
    for offset, _ in _broadcast_waves(db, item):
        name = _broadcast_offset_job_name(broadcast_id, offset)
        for job in job_queue.get_jobs_by_name(name):
            job.schedule_removal()


def _schedule_broadcast_job(job_queue, db: Database, broadcast_id: int) -> None:
    _schedule_broadcast_waves(job_queue, db, broadcast_id)


def _schedule_broadcast_waves(job_queue, db: Database, broadcast_id: int) -> None:
    _cancel_broadcast_jobs(job_queue, db, broadcast_id)
    item = db.get_scheduled_broadcast(broadcast_id)
    if not item:
        return
    waves = _broadcast_waves(db, item)
    if not waves:
        # No audience → finalize via job tick (needs context for admin report).
        _broadcast_run_once(
            job_queue,
            _run_scheduled_broadcast,
            when=0.0,
            data={"broadcast_id": broadcast_id, "finalize_empty": True},
            name=f"broadcast_{broadcast_id}_empty",
        )
        return
    now = datetime.now(timezone.utc)
    sent = db.get_broadcast_sent_offsets(broadcast_id)
    for offset, due_utc in waves:
        if offset in sent:
            continue
        when = max(0.0, (due_utc - now).total_seconds())
        _broadcast_run_once(
            job_queue,
            _run_scheduled_broadcast,
            when=when,
            data={"broadcast_id": broadcast_id, "utc_offset": offset},
            name=_broadcast_offset_job_name(broadcast_id, offset),
        )


async def _run_broadcast_offset_wave(
    context: ContextTypes.DEFAULT_TYPE, item, utc_offset: int
) -> None:
    db: Database = context.application.bot_data["db"]
    if utc_offset in db.get_broadcast_sent_offsets(item.id):
        return
    source_lang = db.get_user_locale(item.created_by) or DEFAULT_LOCALE
    recipients = _parse_broadcast_recipient_ids(item.recipient_ids or "")
    sent, failed, _total = await _send_admin_broadcast(
        context,
        item.msg_type,
        item.text,
        broadcast_id=item.id,
        source_lang=source_lang,
        recipient_ids=recipients or None,
        utc_offset_filter=utc_offset,
    )
    # Max channel: one wave — do not burn the offset / mark sent on API failure.
    if item.msg_type == "max" and sent <= 0:
        logger.warning(
            "Max broadcast %s wave failed (sent=%s failed=%s) — not recording offset",
            item.id,
            sent,
            failed,
        )
        return
    db.record_broadcast_offset_sent(item.id, utc_offset, sent)
    await _maybe_finish_broadcast(context, item)


async def _maybe_finish_broadcast(
    context: ContextTypes.DEFAULT_TYPE, item
) -> None:
    db: Database = context.application.bot_data["db"]
    waves = _broadcast_waves(db, item)
    target_offsets = {offset for offset, _ in waves}
    if not target_offsets.issubset(db.get_broadcast_sent_offsets(item.id)):
        return
    if item.msg_type == "max":
        sent = db.get_broadcast_sent_count(item.id)
        total = 1
        if sent <= 0:
            logger.warning(
                "Max broadcast %s finish skipped — no successful delivery",
                item.id,
            )
            return
    else:
        recipients = _broadcast_recipient_ids(
            db,
            item.msg_type,
            _parse_broadcast_recipient_ids(item.recipient_ids or "") or None,
        )
        total = len([uid for uid in recipients if not db.is_bot_blocked(uid)])
        sent = db.get_broadcast_sent_count(item.id)
    await _report_broadcast_done(
        context,
        item.created_by,
        sent=sent,
        total=total,
    )
    db.mark_scheduled_broadcast_sent(item.id)


def _claim_broadcast_send(bot_data: dict, broadcast_id: int) -> bool:
    """Prevent double-send if a job and the pending poll race."""
    sending: set[int] = bot_data.setdefault("sending_broadcasts", set())
    if broadcast_id in sending:
        return False
    sending.add(broadcast_id)
    return True


def _release_broadcast_send(bot_data: dict, broadcast_id: int) -> None:
    sending = bot_data.get("sending_broadcasts")
    if isinstance(sending, set):
        sending.discard(broadcast_id)


def _claim_broadcast_wave_send(
    bot_data: dict, broadcast_id: int, utc_offset: int
) -> bool:
    sending: set[tuple[int, int]] = bot_data.setdefault("sending_broadcast_waves", set())
    key = (broadcast_id, int(utc_offset))
    if key in sending:
        return False
    sending.add(key)
    return True


def _release_broadcast_wave_send(
    bot_data: dict, broadcast_id: int, utc_offset: int
) -> None:
    sending = bot_data.get("sending_broadcast_waves")
    if isinstance(sending, set):
        sending.discard((broadcast_id, int(utc_offset)))


async def _broadcast_wave_task(
    context: ContextTypes.DEFAULT_TYPE, item, utc_offset: int
) -> None:
    bot_data = context.application.bot_data
    try:
        await _run_broadcast_offset_wave(context, item, utc_offset)
    finally:
        _release_broadcast_wave_send(bot_data, item.id, utc_offset)


async def _broadcast_full_task(
    context: ContextTypes.DEFAULT_TYPE, broadcast_id: int
) -> None:
    bot_data = context.application.bot_data
    db: Database = bot_data["db"]
    try:
        item = db.get_scheduled_broadcast(broadcast_id)
        if not item:
            return
        source_lang = db.get_user_locale(item.created_by) or DEFAULT_LOCALE
        recipients = _parse_broadcast_recipient_ids(item.recipient_ids or "")
        sent, failed, total = await _send_admin_broadcast(
            context,
            item.msg_type,
            item.text,
            broadcast_id=broadcast_id,
            source_lang=source_lang,
            recipient_ids=recipients or None,
        )
        # Max channel blast is one post — do not mark sent when the API call failed
        # (otherwise admin UI shows done and resend is blocked until manual reset).
        if item.msg_type == "max" and sent <= 0:
            logger.warning(
                "Max broadcast %s not marked sent (sent=%s failed=%s)",
                broadcast_id,
                sent,
                failed,
            )
        else:
            db.mark_scheduled_broadcast_sent(broadcast_id)
        await _report_broadcast_done(
            context,
            item.created_by,
            sent=sent,
            total=total,
        )
    finally:
        _release_broadcast_send(bot_data, broadcast_id)


def _kick_broadcast_wave(
    context: ContextTypes.DEFAULT_TYPE, item, utc_offset: int
) -> bool:
    """Claim a TZ wave and send it off the JobQueue tick (create_task)."""
    bot_data = context.application.bot_data
    if not _claim_broadcast_wave_send(bot_data, item.id, int(utc_offset)):
        return False
    context.application.create_task(
        _broadcast_wave_task(context, item, int(utc_offset)),
        name=_broadcast_offset_job_name(item.id, int(utc_offset)),
    )
    return True


def _kick_broadcast_full(
    context: ContextTypes.DEFAULT_TYPE, broadcast_id: int
) -> bool:
    """Claim a full-blast send and run it off the JobQueue tick."""
    bot_data = context.application.bot_data
    if not _claim_broadcast_send(bot_data, int(broadcast_id)):
        return False
    context.application.create_task(
        _broadcast_full_task(context, int(broadcast_id)),
        name=_broadcast_job_name(int(broadcast_id)),
    )
    return True


async def _send_max_channel_broadcast(
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    broadcast_id: int,
) -> tuple[int, int, int]:
    """Post one message to the official Max channel. Returns (sent, failed, total)."""
    import max_api
    import max_bot

    db: Database = context.application.bot_data["db"]
    item = db.get_scheduled_broadcast(broadcast_id)
    if item is not None and getattr(item, "sent_at", None):
        return 1, 0, 1
    if db.get_broadcast_sent_count(broadcast_id) > 0:
        return 1, 0, 1
    pin = bool(getattr(item, "pin_message", False)) if item is not None else False
    html = max_bot.telegram_html_to_max_html(text or "").strip() or (text or "").strip()
    try:
        await asyncio.to_thread(
            max_bot.send_to_official_channel,
            html,
            pin=pin,
            text_format="html",
        )
    except max_api.MaxApiError as exc:
        logger.warning(
            "Max channel broadcast %s failed status=%s code=%s",
            broadcast_id,
            exc.status_code,
            exc.code,
        )
        metrics.record_broadcast_delivery(
            msg_type="max", outcome="failed", count=1
        )
        return 0, 1, 1
    except Exception:
        logger.exception("Max channel broadcast %s failed", broadcast_id)
        metrics.record_broadcast_delivery(
            msg_type="max", outcome="failed", count=1
        )
        return 0, 1, 1
    metrics.record_broadcast_delivery(msg_type="max", outcome="sent", count=1)
    return 1, 0, 1


async def _send_admin_broadcast(
    context: ContextTypes.DEFAULT_TYPE,
    msg_type: str,
    text: str,
    *,
    broadcast_id: int,
    source_lang: str | None = None,
    recipient_ids: list[int] | None = None,
    utc_offset_filter: int | None = None,
) -> tuple[int, int, int]:
    if msg_type == "max":
        return await _send_max_channel_broadcast(
            context, text, broadcast_id=broadcast_id
        )
    db: Database = context.application.bot_data["db"]
    user_ids = _broadcast_recipient_ids(db, msg_type, recipient_ids)
    user_ids = [uid for uid in user_ids if not db.is_bot_blocked(uid)]
    # send-now (full blast) and timezone waves can overlap; deliveries PK only
    # updates message_id — without this filter Telegram gets a second DM.
    already = {uid for uid, _ in db.get_broadcast_deliveries(broadcast_id)}
    if already:
        user_ids = [uid for uid in user_ids if uid not in already]
    if utc_offset_filter is not None:
        default_off = _default_broadcast_utc_offset()
        offsets = db.get_schedule_utc_offsets_for_users(user_ids)
        user_ids = [
            uid
            for uid in user_ids
            if (offsets.get(uid) if offsets.get(uid) is not None else default_off)
            == int(utc_offset_filter)
        ]
    source = source_lang or DEFAULT_LOCALE
    locale_rows = db.get_user_locales(user_ids)
    user_locales = {
        uid: locale_rows.get(uid) or DEFAULT_LOCALE for uid in user_ids
    }
    translations = await asyncio.to_thread(
        build_translations,
        text,
        source,
        set(user_locales.values()),
    )
    up_count, down_count = db.get_broadcast_feedback_counts(broadcast_id)
    sent = failed = 0
    for uid in user_ids:
        locale = user_locales[uid]
        body = translations.get(locale, text)
        footer = t(
            "broadcast_footer",
            locale,
            type=_broadcast_type_label(msg_type, locale),
        )
        message = f"{body}\n\n{footer}"
        feedback_kb = broadcast_feedback_keyboard(
            broadcast_id, up_count, down_count, locale
        )
        # Inline feedback + «main menu» button; reply keyboard is restored when
        # the user taps the button (pulse+delete loses the menu on Android).
        result = await _send_dm_html(
            context.bot,
            db,
            uid,
            message,
            reply_markup=feedback_kb,
            return_message_id=True,
            outbound_kind=f"broadcast:{broadcast_id}",
        )
        status, message_id = result if isinstance(result, tuple) else (result, None)
        if status == "sent":
            sent += 1
            if message_id is not None:
                db.add_broadcast_delivery(broadcast_id, uid, message_id)
        else:
            failed += 1
        await asyncio.sleep(_BROADCAST_SEND_PAUSE)
    # TZ waves discard the failure count; the metric keeps it observable.
    metrics.record_broadcast_delivery(
        msg_type=msg_type, outcome="sent", count=sent
    )
    metrics.record_broadcast_delivery(
        msg_type=msg_type, outcome="failed", count=failed
    )
    if sent:
        _feedback_pushed_counts[broadcast_id] = (up_count, down_count)
    return sent, failed, len(user_ids)


# Consecutive network errors after which Telegram counts as unreachable.
_FEEDBACK_REFRESH_MAX_NETWORK_ERRORS = 3
# Seconds before each retry of the deliveries that a network error left stale.
_FEEDBACK_REFRESH_RETRY_DELAYS = (30, 120, 600)
# Telegram refuses to edit a message older than ~48h; stop sweeping slightly
# earlier so the last pass still lands (same limit as the alert delete purge).
_BROADCAST_KEYBOARD_EDIT_WINDOW = timedelta(hours=47)
# broadcast_id -> vote counts that reached the delivered keyboards.
_feedback_pushed_counts: dict[int, tuple[int, int]] = {}


async def _refresh_broadcast_feedback_keyboards(
    context: ContextTypes.DEFAULT_TYPE,
    broadcast_id: int,
    deliveries: list[tuple[int, int]] | None = None,
) -> list[tuple[int, int]]:
    """Push current vote counts; return deliveries a network error left stale."""
    db: Database = context.application.bot_data["db"]
    up_count, down_count = db.get_broadcast_feedback_counts(broadcast_id)
    # A retry passes only the deliveries a network error left stale; the other
    # deliveries of the broadcast keep their older counts.
    full_pass = deliveries is None
    if deliveries is None:
        deliveries = db.get_broadcast_deliveries(broadcast_id)
    locales = db.get_user_locales([uid for uid, _ in deliveries])
    failed: list[tuple[int, int]] = []
    refused = 0
    error_streak = 0
    last_error: NetworkError | None = None
    for index, (uid, message_id) in enumerate(deliveries):
        # Application.stop() waits for this task; end it quickly.
        if not context.application.running:
            break
        lang = locales.get(uid) or DEFAULT_LOCALE
        markup = broadcast_feedback_keyboard(
            broadcast_id, up_count, down_count, lang
        )
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=uid,
                message_id=message_id,
                reply_markup=markup,
            )
            error_streak = 0
        except BadRequest as exc:
            error_streak = 0
            if not _is_unchanged_message_edit(exc):
                refused += 1
        except Forbidden:
            error_streak = 0
            refused += 1
        except NetworkError as exc:
            last_error = exc
            failed.append((uid, message_id))
            error_streak += 1
            if error_streak >= _FEEDBACK_REFRESH_MAX_NETWORK_ERRORS:
                # Each timeout costs seconds; keep the rest for the retry.
                failed.extend(deliveries[index + 1 :])
                break
        await asyncio.sleep(0.05)
    if failed:
        logger.warning(
            "Broadcast %s feedback refresh left %s of %s deliveries stale: %s",
            broadcast_id,
            len(failed),
            len(deliveries),
            last_error,
        )
    if refused:
        logger.warning(
            "Broadcast %s feedback refresh: Telegram refused %s of %s deliveries",
            broadcast_id,
            refused,
            len(deliveries),
        )
    if not failed and full_pass and context.application.running:
        _feedback_pushed_counts[broadcast_id] = (up_count, down_count)
    return failed


async def _wait_while_running(application: Application, seconds: int) -> None:
    for _ in range(seconds):
        if not application.running:
            return
        await asyncio.sleep(1)


# broadcast_id -> another vote arrived while the refresh was running.
_feedback_refresh_pending: dict[int, bool] = {}


async def _run_broadcast_feedback_refresh(
    context: ContextTypes.DEFAULT_TYPE,
    broadcast_id: int,
) -> None:
    deliveries: list[tuple[int, int]] | None = None
    retries = 0
    try:
        while True:
            failed = await _refresh_broadcast_feedback_keyboards(
                context, broadcast_id, deliveries
            )
            if not _feedback_refresh_pending[broadcast_id]:
                if (
                    not failed
                    or retries >= len(_FEEDBACK_REFRESH_RETRY_DELAYS)
                    or not context.application.running
                ):
                    return
                await _wait_while_running(
                    context.application, _FEEDBACK_REFRESH_RETRY_DELAYS[retries]
                )
                deliveries = failed
                retries += 1
            if _feedback_refresh_pending[broadcast_id]:
                # New votes also changed counts on deliveries already updated.
                _feedback_refresh_pending[broadcast_id] = False
                deliveries, retries = None, 0
    finally:
        _feedback_refresh_pending.pop(broadcast_id, None)


async def refresh_broadcast_feedback_keyboards(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    db: Database = context.application.bot_data["db"]
    now = datetime.now(timezone.utc)
    pushed = current = expired = stale_total = 0
    for item in db.get_sent_broadcasts(retention_days=BROADCAST_RETENTION_DAYS):
        sent_at = _parse_utc(item.sent_at)
        # All deliveries went out before sent_at and Telegram stopped editing
        # them ~48h later; a pass over them can only be refused.
        if sent_at is None or now - sent_at > _BROADCAST_KEYBOARD_EDIT_WINDOW:
            _feedback_pushed_counts.pop(item.id, None)
            expired += 1
            continue
        if _feedback_pushed_counts.get(item.id) == db.get_broadcast_feedback_counts(
            item.id
        ):
            current += 1
            continue
        if not db.get_broadcast_deliveries(item.id):
            continue
        stale = await _refresh_broadcast_feedback_keyboards(context, item.id)
        pushed += 1
        stale_total += len(stale)
    logger.info(
        "Broadcast feedback refresh: %s broadcast(s) pushed, %s already current, "
        "%s past Telegram's edit window, %s delivery(ies) stale",
        pushed,
        current,
        expired,
        stale_total,
    )


async def on_broadcast_feedback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query:
        return
    if not query.data:
        return
    parts = query.data.split(":")
    if len(parts) != 3 or parts[0] != "bcf":
        return
    vote_key, raw_id = parts[1], parts[2]
    if vote_key not in ("up", "down") or not raw_id.isdigit():
        return
    vote = 1 if vote_key == "up" else -1
    broadcast_id = int(raw_id)
    user_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(context, user_id)
    current = db.get_broadcast_feedback_vote(broadcast_id, user_id)
    if current == vote:
        db.clear_broadcast_feedback(broadcast_id, user_id)
    elif not db.set_broadcast_feedback(broadcast_id, user_id, vote):
        # Row purged after retention; Telegram still shows the old keyboard.
        try:
            await query.answer(t("broadcast_feedback_expired", lang), show_alert=True)
        except BadRequest:
            pass
        if query.message:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except (BadRequest, Forbidden):
                pass
        return
    try:
        await query.answer()
    except BadRequest:
        pass
    up_count, down_count = db.get_broadcast_feedback_counts(broadcast_id)
    markup = broadcast_feedback_keyboard(broadcast_id, up_count, down_count, lang)
    if query.message:
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except (BadRequest, Forbidden):
            pass
    # History copies are not in broadcast_deliveries. A tap rewrites only the
    # clicked message unless we also push the same counts to every delivery.
    # One refresh per broadcast; repeat votes re-run it with fresh counts.
    if broadcast_id in _feedback_refresh_pending:
        _feedback_refresh_pending[broadcast_id] = True
        return
    _feedback_refresh_pending[broadcast_id] = False
    context.application.create_task(
        _run_broadcast_feedback_refresh(context, broadcast_id),
        update=update,
        name=f"broadcast_feedback_refresh_{broadcast_id}",
    )


async def on_dm_main_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Restore the sticky reply keyboard after an inline-only system DM."""
    query = update.callback_query
    if not query:
        return
    try:
        await query.answer()
    except BadRequest:
        pass
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    await context.bot.send_message(
        reply_chat_id(update),
        t("menu_main", lang),
        reply_markup=_menu(lang, user_id),
    )


async def _report_broadcast_done(
    context: ContextTypes.DEFAULT_TYPE,
    admin_id: int,
    *,
    sent: int,
    total: int,
) -> None:
    db: Database = context.application.bot_data["db"]
    lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
    blocked_users = db.get_bot_stats().blocked_users
    text = t(
        "broadcast_done",
        lang,
        sent=sent,
        blocked_users=blocked_users,
        total=total,
    )
    analytics.capture(
        admin_id,
        "broadcast_completed",
        {"sent": sent, "total": total, "blocked_users": blocked_users},
    )
    try:
        await context.bot.send_message(admin_id, text)
    except (BadRequest, Forbidden) as exc:
        logger.warning("Cannot send broadcast stats to admin %s: %s", admin_id, exc)


async def admin_schedule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    if not _is_admin(user_id):
        return ConversationHandler.END
    lang = _user_lang(context, user_id)
    data = query.data
    schedule = dict(context.user_data.get("schedule") or {})
    db: Database = context.application.bot_data["db"]

    if data == "sched:noop":
        return ADMIN_MSG_SCHEDULE
    show_pin = context.user_data.get("admin_msg_type") == "max"
    calendar_edit = _calendar_message(
        data,
        prefix="sched",
        lang=lang,
        schedule=schedule,
        time_title=t("schedule_title", lang),
        show_send_now=True,
        show_pin=show_pin,
        pin_message=_admin_pin_enabled(context) if show_pin else False,
    )
    if calendar_edit is not None:
        text, markup = calendar_edit
        await query.edit_message_text(text, reply_markup=markup)
        return ADMIN_MSG_SCHEDULE
    if data == "sched:pin":
        if context.user_data.get("admin_msg_type") != "max":
            return ADMIN_MSG_SCHEDULE
        context.user_data["admin_pin_message"] = not _admin_pin_enabled(context)
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE
    if data == "sched:toggle_min":
        schedule["show_minutes"] = True
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE
    if data == "sched:date_next":
        schedule["date_page"] = int(schedule.get("date_page", 0)) + 1
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE
    if data.startswith("sched:date:"):
        schedule["date_offset"] = int(data.split(":")[2])
        schedule["date_page"] = int(schedule["date_offset"]) // 3
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE
    if data.startswith("sched:hour:"):
        schedule["hour"] = int(data.split(":")[2])
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE
    if data.startswith("sched:min:"):
        schedule["minute"] = int(data.split(":")[2])
        schedule["show_minutes"] = True
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE
    if data == "sched:saved":
        hour, minute = db.get_saved_schedule(user_id)
        if hour is not None and minute is not None:
            schedule["hour"] = hour
            schedule["minute"] = minute
            schedule["show_minutes"] = True
            context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("schedule_title", lang),
            reply_markup=_schedule_kb(lang, schedule, context),
        )
        return ADMIN_MSG_SCHEDULE

    msg_type = context.user_data.get("admin_msg_type", "bot_update")
    text = context.user_data.get("admin_msg_text", "")
    recipient_ids_raw = _dump_broadcast_recipient_ids(
        context.user_data.get("admin_recipient_ids")
    )
    pin_message = msg_type == "max" and _admin_pin_enabled(context)
    if data == "sched:now":
        # Offload to job queue so the conversation handler returns immediately
        # and the bot keeps processing other updates while the mass send runs.
        scheduled_at = datetime.now(timezone.utc).isoformat()
        broadcast_id = db.add_scheduled_broadcast(
            msg_type,
            text,
            scheduled_at,
            user_id,
            recipient_ids=recipient_ids_raw,
            pin_message=pin_message,
        )
        context.user_data.clear()
        try:
            await query.edit_message_text(t("broadcast_started", lang))
        except BadRequest:
            pass
        _broadcast_run_once(
            context.job_queue,
            _run_scheduled_broadcast,
            when=0,
            data={"broadcast_id": broadcast_id},
            name=_broadcast_job_name(broadcast_id),
        )
        await context.bot.send_message(
            user_id, t("menu_broadcast", lang), reply_markup=broadcast_menu_inline(lang)
        )
        return ConversationHandler.END

    if data == "sched:apply":
        if schedule.get("hour") is None or schedule.get("minute") is None:
            await query.answer(t("schedule_pick_minutes", lang), show_alert=True)
            return ADMIN_MSG_SCHEDULE
        hour = int(schedule["hour"])
        minute = int(schedule["minute"])
        db.set_saved_schedule(user_id, hour, minute)
        scheduled_at = _schedule_to_utc_iso(schedule)
        broadcast_id = db.add_scheduled_broadcast(
            msg_type,
            text,
            scheduled_at,
            user_id,
            recipient_ids=recipient_ids_raw,
            pin_message=pin_message,
        )
        context.user_data.clear()
        _schedule_broadcast_waves(context.job_queue, db, broadcast_id)
        when_local = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00")).astimezone(
            SCHEDULE_TZ
        )
        when_label = when_local.strftime("%d.%m.%Y %H:%M MSK")
        msk_due = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
        if msk_due.tzinfo is None:
            msk_due = msk_due.replace(tzinfo=timezone.utc)
        if msk_due <= datetime.now(timezone.utc):
            try:
                await query.edit_message_text(t("broadcast_started", lang))
            except BadRequest:
                pass
        else:
            await query.edit_message_text(
                t("broadcast_scheduled", lang, when=when_label)
            )
        await context.bot.send_message(user_id, t("menu_broadcast", lang), reply_markup=broadcast_menu_inline(lang))
        return ConversationHandler.END

    return ADMIN_MSG_SCHEDULE


async def _run_scheduled_broadcast(context: ContextTypes.DEFAULT_TYPE) -> None:
    """JobQueue entry: kick send onto create_task so the executor stays free."""
    broadcast_id = int(context.job.data["broadcast_id"])
    bot_data = context.application.bot_data
    db: Database = bot_data["db"]

    if context.job.data.get("finalize_empty"):
        item = db.get_scheduled_broadcast(broadcast_id)
        if item and not _broadcast_waves(db, item):
            await _maybe_finish_broadcast(context, item)
        return

    utc_offset = context.job.data.get("utc_offset")
    if utc_offset is None:
        _kick_broadcast_full(context, broadcast_id)
        return

    item = db.get_scheduled_broadcast(broadcast_id)
    if not item:
        return
    _kick_broadcast_wave(context, item, int(utc_offset))


async def admin_sent_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not _can_use_admin_tools(user_id):
        return
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    items = db.get_sent_broadcasts(retention_days=BROADCAST_RETENTION_DAYS)
    if not items:
        await update.effective_message.reply_text(
            t("sent_empty", lang),
            reply_markup=broadcast_menu_inline(lang),
        )
        return

    await update.effective_message.reply_text(
        t("sent_list_title", lang),
        reply_markup=broadcast_menu_inline(lang),
    )
    for item in items:
        message, markup = _admin_sent_broadcast_message(db, item, lang)
        await _send_admin_preview_message(
            context.bot,
            user_id,
            message,
            reply_markup=markup,
        )


async def purge_old_broadcasts(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    removed = db.purge_old_sent_broadcasts(retention_days=BROADCAST_RETENTION_DAYS)
    if removed:
        logger.info("Purged %s sent broadcast(s) older than %s days", removed, BROADCAST_RETENTION_DAYS)


async def admin_scheduled_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not _can_use_admin_tools(user_id):
        return
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    items = db.get_unsent_scheduled_broadcasts()
    if not items:
        await update.effective_message.reply_text(
            t("scheduled_empty", lang),
            reply_markup=broadcast_menu_inline(lang),
        )
        return

    lines = [t("scheduled_list_title", lang)]
    ids: list[int] = []
    for item in items:
        ids.append(item.id)
        lines.append(
            t(
                "scheduled_line",
                lang,
                id=item.id,
                when=_format_scheduled_at_label(item.scheduled_at),
                type=_broadcast_type_label(item.msg_type, lang),
                preview=_scheduled_text_preview(item.text),
            )
        )
    await update.effective_message.reply_text(
        "\n\n".join(lines),
        reply_markup=scheduled_list_keyboard(ids, lang),
    )


async def on_sb_edit_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if not _is_admin(query.from_user.id):
        return
    lang = _user_lang(context, query.from_user.id)
    broadcast_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    item = db.get_scheduled_broadcast(broadcast_id)
    if not item:
        await query.edit_message_text(t("scheduled_not_found", lang))
        return
    await query.edit_message_text(
        t("scheduled_edit_menu", lang, id=broadcast_id),
        reply_markup=scheduled_edit_keyboard(broadcast_id, lang),
    )


async def on_sb_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    if not _is_admin(user_id):
        return
    lang = _user_lang(context, user_id)
    broadcast_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    if db.delete_scheduled_broadcast(broadcast_id):
        _cancel_broadcast_jobs(context.application.job_queue, db, broadcast_id)
        await query.edit_message_text(t("scheduled_deleted", lang, id=broadcast_id))
    else:
        await query.edit_message_text(t("scheduled_not_found", lang))
    await context.bot.send_message(
        user_id,
        t("menu_broadcast", lang),
        reply_markup=broadcast_menu_inline(lang),
    )


async def _go_sb_edit_text_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str, broadcast_id: int
) -> None:
    user_id = update.effective_user.id
    db: Database = context.application.bot_data["db"]
    item = db.get_scheduled_broadcast(broadcast_id)
    if not item:
        await context.bot.send_message(user_id, t("scheduled_not_found", lang))
        context.user_data.pop("sb_edit_mode", None)
        context.user_data.pop("sb_edit_id", None)
        return
    current = item.text or "—"
    markup = admin_wizard_menu(lang, back=False)
    body = t("scheduled_edit_text_prompt", lang, id=broadcast_id, text=current)
    if len(body) <= 4096:
        try:
            await context.bot.send_message(
                user_id, body, parse_mode=ParseMode.HTML, reply_markup=markup
            )
            return
        except BadRequest:
            pass
    # Full text may exceed one Telegram message or break HTML — send separately.
    for i in range(0, max(len(current), 1), 4096):
        chunk = current[i : i + 4096]
        try:
            await context.bot.send_message(user_id, chunk, parse_mode=ParseMode.HTML)
        except BadRequest:
            await context.bot.send_message(user_id, chunk)
    await context.bot.send_message(
        user_id,
        t("scheduled_edit_text_ask", lang, id=broadcast_id),
        reply_markup=markup,
    )


async def _go_sb_edit_time_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str, broadcast_id: int
) -> None:
    user_id = update.effective_user.id
    db: Database = context.application.bot_data["db"]
    item = db.get_scheduled_broadcast(broadcast_id)
    if not item:
        await context.bot.send_message(user_id, t("scheduled_not_found", lang))
        context.user_data.pop("sb_edit_mode", None)
        return
    context.user_data["schedule"] = _utc_iso_to_schedule(item.scheduled_at)
    context.user_data["admin_msg_type"] = item.msg_type
    context.user_data["admin_pin_message"] = bool(
        getattr(item, "pin_message", False)
    )
    await context.bot.send_message(
        user_id,
        t("scheduled_edit_time_title", lang, id=broadcast_id),
        reply_markup=_schedule_kb(
            lang,
            context.user_data["schedule"],
            context,
            prefix="sb_sched",
            show_send_now=False,
            msg_type=item.msg_type,
        ),
    )


def _clear_main_conversation(
    context: ContextTypes.DEFAULT_TYPE, update: Update
) -> None:
    conv = context.application.bot_data.get("main_conv")
    if conv is None:
        return
    try:
        key = conv._get_key(update)
    except Exception:
        return
    if key in conv._conversations:
        del conv._conversations[key]


def _parse_sb_edit_f_id(callback_data: str) -> int:
    # sb_edit_f:{id}:text|time — id is parts[1], not parts[2]
    return int(callback_data.split(":")[1])


async def on_sb_edit_text_click(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if not _is_admin(query.from_user.id):
        return
    lang = _user_lang(context, query.from_user.id)
    broadcast_id = _parse_sb_edit_f_id(query.data)
    db: Database = context.application.bot_data["db"]
    if not db.get_scheduled_broadcast(broadcast_id):
        await query.edit_message_text(t("scheduled_not_found", lang))
        return
    _clear_main_conversation(context, update)
    context.user_data.clear()
    context.user_data["sb_edit_id"] = broadcast_id
    context.user_data["sb_edit_mode"] = "text"
    try:
        await query.edit_message_text(t("scheduled_edit_text", lang))
    except BadRequest:
        pass
    await _go_sb_edit_text_prompt(update, context, lang, broadcast_id)


async def on_sb_edit_time_click(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if not _is_admin(query.from_user.id):
        return
    lang = _user_lang(context, query.from_user.id)
    broadcast_id = _parse_sb_edit_f_id(query.data)
    db: Database = context.application.bot_data["db"]
    if not db.get_scheduled_broadcast(broadcast_id):
        await query.edit_message_text(t("scheduled_not_found", lang))
        return
    _clear_main_conversation(context, update)
    context.user_data.clear()
    context.user_data["sb_edit_id"] = broadcast_id
    context.user_data["sb_edit_mode"] = "schedule"
    try:
        await query.edit_message_text(t("scheduled_edit_time", lang))
    except BadRequest:
        pass
    await _go_sb_edit_time_prompt(update, context, lang, broadcast_id)


async def receive_sb_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data.get("sb_edit_mode") != "text":
        return
    # Admin edit is DM-only; group/forum posts must not rewrite the draft.
    if not is_private_chat(update):
        return
    user_id = update.effective_user.id
    if not _is_admin(user_id):
        return
    lang = _user_lang(context, user_id)
    broadcast_id = context.user_data.get("sb_edit_id")
    if not broadcast_id:
        context.user_data.pop("sb_edit_mode", None)
        return

    msg = update.effective_message
    # Private alert topics are for alerts only — ignore edit input there.
    from dm_topics import private_ui_should_go_to_general

    if msg is not None and private_ui_should_go_to_general(msg):
        return
    plain = (msg.text or "").strip()
    if is_menu_button(plain) or plain in all_wizard_nav_buttons():
        context.user_data.clear()
        await update.effective_message.reply_text(
            t("menu_broadcast", lang),
            reply_markup=broadcast_menu_inline(lang),
        )
        return
    if not plain:
        await update.effective_message.reply_text(t("broadcast_empty", lang))
        return

    text = (msg.text_html or plain).strip()
    db: Database = context.application.bot_data["db"]
    if not db.update_scheduled_broadcast(int(broadcast_id), text=text):
        await update.effective_message.reply_text(t("scheduled_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("scheduled_updated", lang, id=broadcast_id),
            reply_markup=broadcast_menu_inline(lang),
        )
    context.user_data.clear()


async def on_sb_sched_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if context.user_data.get("sb_edit_mode") != "schedule":
        if query:
            await query.answer()
        return
    await admin_sb_schedule_callback(update, context)


async def admin_sb_schedule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _conv_states()
    ADMIN_MSG_TYPE = _st["ADMIN_MSG_TYPE"]
    ADMIN_MSG_TEXT = _st["ADMIN_MSG_TEXT"]
    ADMIN_MSG_SCHEDULE = _st["ADMIN_MSG_SCHEDULE"]
    ADMIN_MSG_AUDIENCE = _st["ADMIN_MSG_AUDIENCE"]
    ADMIN_MSG_IDS = _st["ADMIN_MSG_IDS"]
    ADMIN_SB_EDIT_SCHEDULE = _st["ADMIN_SB_EDIT_SCHEDULE"]
    ADMIN_SB_EDIT_TEXT = _st["ADMIN_SB_EDIT_TEXT"]
    _set_wizard_back = _st["_set_wizard_back"]

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    if not _is_admin(user_id):
        return ConversationHandler.END
    lang = _user_lang(context, user_id)
    broadcast_id = context.user_data.get("sb_edit_id")
    if not broadcast_id:
        return ConversationHandler.END

    data = query.data
    schedule = dict(context.user_data.get("schedule") or {})
    db: Database = context.application.bot_data["db"]
    item = db.get_scheduled_broadcast(int(broadcast_id))
    if not item:
        await query.edit_message_text(t("scheduled_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END

    if data == "sb_sched:noop":
        return ADMIN_SB_EDIT_SCHEDULE
    time_title = t("scheduled_edit_time_title", lang, id=broadcast_id)
    show_pin = item.msg_type == "max"
    context.user_data["admin_msg_type"] = item.msg_type
    calendar_edit = _calendar_message(
        data,
        prefix="sb_sched",
        lang=lang,
        schedule=schedule,
        time_title=time_title,
        show_send_now=False,
        show_pin=show_pin,
        pin_message=_admin_pin_enabled(context) if show_pin else False,
    )
    if calendar_edit is not None:
        text, markup = calendar_edit
        await query.edit_message_text(text, reply_markup=markup)
        return ADMIN_SB_EDIT_SCHEDULE
    if data == "sb_sched:pin":
        if item.msg_type != "max":
            return ADMIN_SB_EDIT_SCHEDULE
        context.user_data["admin_pin_message"] = not _admin_pin_enabled(context)
        await query.edit_message_text(
            time_title,
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE
    if data == "sb_sched:toggle_min":
        schedule["show_minutes"] = True
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            time_title,
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE
    if data == "sb_sched:date_next":
        schedule["date_page"] = int(schedule.get("date_page", 0)) + 1
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            time_title,
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE
    if data.startswith("sb_sched:date:"):
        schedule["date_offset"] = int(data.split(":")[2])
        schedule["date_page"] = int(schedule["date_offset"]) // 3
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            time_title,
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE
    if data.startswith("sb_sched:hour:"):
        schedule["hour"] = int(data.split(":")[2])
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("scheduled_edit_time_title", lang, id=broadcast_id),
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE
    if data.startswith("sb_sched:min:"):
        schedule["minute"] = int(data.split(":")[2])
        schedule["show_minutes"] = True
        context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("scheduled_edit_time_title", lang, id=broadcast_id),
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE
    if data == "sb_sched:saved":
        hour, minute = db.get_saved_schedule(user_id)
        if hour is not None and minute is not None:
            schedule["hour"] = hour
            schedule["minute"] = minute
            schedule["show_minutes"] = True
            context.user_data["schedule"] = schedule
        await query.edit_message_text(
            t("scheduled_edit_time_title", lang, id=broadcast_id),
            reply_markup=_schedule_kb(
                lang,
                schedule,
                context,
                prefix="sb_sched",
                show_send_now=False,
                msg_type=item.msg_type,
            ),
        )
        return ADMIN_SB_EDIT_SCHEDULE

    if data == "sb_sched:apply":
        if schedule.get("hour") is None or schedule.get("minute") is None:
            await query.answer(t("schedule_pick_minutes", lang), show_alert=True)
            return ADMIN_SB_EDIT_SCHEDULE
        hour = int(schedule["hour"])
        minute = int(schedule["minute"])
        db.set_saved_schedule(user_id, hour, minute)
        scheduled_at = _schedule_to_utc_iso(schedule)
        msk_due = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
        if msk_due.tzinfo is None:
            msk_due = msk_due.replace(tzinfo=timezone.utc)
        when = (msk_due - datetime.now(timezone.utc)).total_seconds()
        pin_kw: dict[str, object] = {"scheduled_at": scheduled_at}
        if item.msg_type == "max":
            pin_kw["pin_message"] = _admin_pin_enabled(context)
        if not db.update_scheduled_broadcast(int(broadcast_id), **pin_kw):
            await query.edit_message_text(t("scheduled_not_found", lang))
        else:
            db.reset_broadcast_send_progress(int(broadcast_id))
            _schedule_broadcast_waves(
                context.application.job_queue, db, int(broadcast_id)
            )
            if when <= 0:
                try:
                    await query.edit_message_text(t("broadcast_started", lang))
                except BadRequest:
                    pass
            else:
                when_label = _format_scheduled_at_label(scheduled_at)
                await query.edit_message_text(
                    t("scheduled_updated", lang, id=broadcast_id) + f"\n{when_label}"
                )
        context.user_data.clear()
        await context.bot.send_message(
            user_id,
            t("menu_broadcast", lang),
            reply_markup=broadcast_menu_inline(lang),
        )
        return ConversationHandler.END

    return ADMIN_SB_EDIT_SCHEDULE


async def process_scheduled_broadcasts(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll due TZ waves and kick each as a background task (non-blocking).

    Awaiting the DM loop here starved newer broadcasts behind an old backlog
    and blocked the whole JobQueue (max_instances=1) while /health stayed green.
    """
    db: Database = context.application.bot_data["db"]
    bot_data = context.application.bot_data
    now = datetime.now(timezone.utc)
    sending_full = bot_data.get("sending_broadcasts") or set()
    for item in db.get_unsent_scheduled_broadcasts():
        # sched:now holds sending_broadcasts until mark_sent; wave claim is a
        # separate set — without this skip, due TZ waves double-DM the audience.
        if item.id in sending_full:
            continue
        waves = _broadcast_waves(db, item)
        if not waves:
            await _maybe_finish_broadcast(context, item)
            continue
        sent_offsets = db.get_broadcast_sent_offsets(item.id)
        for offset, due_utc in waves:
            if offset in sent_offsets or due_utc > now:
                continue
            _kick_broadcast_wave(context, item, offset)


async def _restore_broadcast_jobs(app: Application) -> None:
    db: Database = app.bot_data["db"]
    for item in db.get_unsent_scheduled_broadcasts():
        _schedule_broadcast_waves(app.job_queue, db, item.id)


def _manual_template_notice_buttons(db: Database, owner_id: int, subs: list) -> list[tuple[int, str]]:
    from handlers.subscriptions import _owner_sub_numbers

    numbers = _owner_sub_numbers(db, owner_id)
    return [
        (int(sub.id), f"#{numbers.get(int(sub.id), sub.id)} {sub.twitch_username}")
        for sub in subs
    ]


async def send_silent_manual_template_notice(
    bot,
    db: Database,
    *,
    created_by: int,
) -> tuple[int, int, int]:
    """Other-broadcast to owners of enabled manual alerts that never went out.

    Returns (broadcast_id, sent, failed). Safe to re-run: already delivered
    users are skipped, and the row is marked sent before the DM loop so the
    scheduler cannot blast the same text without the setup buttons.
    """
    text = t("manual_template_notice", "ru")
    grouped: dict[int, list] = {}
    for sub in db.list_silent_manual_template_subs():
        grouped.setdefault(int(sub.owner_id), []).append(sub)
    recipient_ids = list(grouped)
    existing = next(
        (
            item
            for item in db.get_sent_broadcasts(retention_days=30)
            if item.msg_type == "other" and item.text == text
        ),
        None,
    )
    if existing is None:
        broadcast_id = db.add_scheduled_broadcast(
            "other",
            text,
            datetime.now(timezone.utc).isoformat(),
            created_by,
            recipient_ids=_dump_broadcast_recipient_ids(recipient_ids),
        )
        # Mark before sending: an unsent due row would be delivered by the
        # normal broadcast job without per-subscription buttons.
        db.mark_scheduled_broadcast_sent(broadcast_id)
    else:
        broadcast_id = int(existing.id)
    already = {uid for uid, _ in db.get_broadcast_deliveries(broadcast_id)}
    locale_rows = db.get_user_locales(recipient_ids)
    sent = failed = 0
    for uid in recipient_ids:
        if uid in already or db.is_bot_blocked(uid):
            continue
        locale = locale_rows.get(uid) or DEFAULT_LOCALE
        body = t("manual_template_notice", locale)
        footer = t(
            "broadcast_footer",
            locale,
            type=_broadcast_type_label("other", locale),
        )
        markup = manual_template_notice_keyboard(
            locale,
            broadcast_id=broadcast_id,
            buttons=_manual_template_notice_buttons(db, uid, grouped[uid]),
        )
        result = await _send_dm_html(
            bot,
            db,
            uid,
            f"{body}\n\n{footer}",
            reply_markup=markup,
            return_message_id=True,
            outbound_kind=f"broadcast:{broadcast_id}",
        )
        status, message_id = result if isinstance(result, tuple) else (result, None)
        if status == "sent":
            sent += 1
            if message_id is not None:
                db.add_broadcast_delivery(broadcast_id, uid, message_id)
        else:
            failed += 1
        await asyncio.sleep(_BROADCAST_SEND_PAUSE)
    metrics.record_broadcast_delivery(msg_type="other", outcome="sent", count=sent)
    metrics.record_broadcast_delivery(msg_type="other", outcome="failed", count=failed)
    logger.info(
        "Manual-template notice broadcast %s sent=%s failed=%s recipients=%s",
        broadcast_id,
        sent,
        failed,
        len(recipient_ids),
    )
    return broadcast_id, sent, failed
