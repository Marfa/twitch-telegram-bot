from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone
from html import escape as html_escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, ContextTypes, ConversationHandler

import beta as beta_features
import premium as prem
from bot_helpers import (
    _menu,
    _pulse_reply_keyboard,
    _pulse_wizard_keyboard,
    _user_lang,
    _wizard,
    delete_chat_message,
    reply_chat_id,
    with_oauth_legal,
)
from db import Database
from i18n import (
    DEFAULT_LOCALE,
    SCHEDULE_TZ,
    all_wizard_nav_buttons,
    format_schedule_month_label,
    format_stream_schedule_date,
    format_stream_schedule_prompt_date,
    format_schedule_slot_label,
    format_stream_schedule_result,
    is_menu_button,
    schedule_calendar_days_keyboard,
    stream_schedule_confirm_keyboard,
    stream_schedule_day_keyboard,
    stream_schedule_duration_keyboard,
    stream_schedule_fix_day_keyboard,
    stream_schedule_mode_keyboard,
    stream_schedule_occupied_keyboard,
    stream_schedule_publish_keyboard,
    stream_schedule_vacation_active_keyboard,
    stream_schedule_vacation_auto_keyboard,
    stream_schedule_vacation_month_keyboard,
    t,
)
from twitch import TwitchClient

logger = logging.getLogger(__name__)

VACATION_AUTO_JOB_NAME = "vacation_auto_exits"
_VACATION_AUTO_INTERVAL_SEC = 300
_DEFERRED_SCHEDULE_JOB_PREFIX = "deferred_schedule_"


def sync_vacation_auto_job(job_queue, db: Database) -> None:
    """Keep vacation auto-exit (and other optional jobs) in sync with DB state."""
    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(job_queue, db)


def deferred_schedule_job_name(user_id: int) -> str:
    return f"{_DEFERRED_SCHEDULE_JOB_PREFIX}{int(user_id)}"


def unschedule_deferred_schedule_job(job_queue, user_id: int) -> None:
    if job_queue is None:
        return
    for job in job_queue.get_jobs_by_name(deferred_schedule_job_name(user_id)):
        job.schedule_removal()


def schedule_deferred_schedule_job(job_queue, user_id: int, at_iso: str) -> None:
    """One-shot Helix publish at Monday 00:00 (user TZ) — not a repeating poller."""
    if job_queue is None:
        return
    name = deferred_schedule_job_name(user_id)
    unschedule_deferred_schedule_job(job_queue, user_id)
    raw = str(at_iso or "").strip()
    try:
        due = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        due = datetime.now(timezone.utc)
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    delay = max(0.0, (due - datetime.now(timezone.utc)).total_seconds())
    # Large grace: if the bot was down past Monday, still fire once on restart.
    grace = max(24 * 3600, int(delay) + 3600)
    job_queue.run_once(
        process_deferred_schedule_publish,
        when=delay,
        data={"owner_id": int(user_id)},
        name=name,
        job_kwargs={
            "id": name,
            "replace_existing": True,
            "misfire_grace_time": grace,
            "coalesce": True,
        },
    )


def restore_deferred_schedule_jobs(job_queue, db: Database) -> None:
    """Re-arm one-shot Monday publishes after process restart."""
    if job_queue is None:
        return
    for user_id, at_iso in db.list_deferred_schedule_publishes():
        schedule_deferred_schedule_job(job_queue, user_id, at_iso)


async def _dismiss_schedule_callback(bot, query) -> None:
    """Remove the callback carrier without leaving a «✓» stub.

    Reply keyboard must stay on a lasting message or be pulsed afterward —
    never rely on the deleted carrier for the menu.
    """
    if not query or not query.message:
        return
    try:
        await delete_chat_message(
            bot,
            query.message.chat_id,
            query.message.message_id,
            kind="bot_own",
        )
    except (BadRequest, Forbidden):
        pass
    except Exception:
        logger.exception("Failed to dismiss schedule callback message")


def _set_vacation_auto_exit_at(
    context: ContextTypes.DEFAULT_TYPE | None,
    db: Database,
    owner_id: int,
    exit_at: str | None,
    *,
    application: Application | None = None,
) -> None:
    db.set_vacation_auto_exit_at(owner_id, exit_at)
    jq = None
    if context is not None:
        jq = context.application.job_queue
    elif application is not None:
        jq = application.job_queue
    sync_vacation_auto_job(jq, db)


def _log_schedule_clear_failed(exc_type: str) -> None:
    logger.warning("Failed to clear Twitch schedule before publish (%s)", exc_type)


_STREAM_TIME_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")
_STREAM_SLOT_LINE_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})\s+(.+)$")
_UTC_OFFSET_PATTERN = re.compile(
    r"^\s*(?:UTC|GMT)?\s*([+-])?\s*(\d{1,2})(?:\s*:\s*(\d{2}))?\s*$",
    re.IGNORECASE,
)
_SCHEDULE_DEFAULT_DURATION_MIN = 120
_UTC_OFFSET_MIN = -12 * 60
_UTC_OFFSET_MAX = 14 * 60


def parse_utc_offset_text(raw: str) -> int | None:
    """Parse 'UTC+3', 'UTC-5', '+5:30', 'UTC' → offset minutes from UTC."""
    text = (raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"(?i)UTC|GMT", text):
        return 0
    match = _UTC_OFFSET_PATTERN.fullmatch(text)
    if not match:
        return None
    sign = -1 if match.group(1) == "-" else 1
    hours = int(match.group(2))
    minutes = int(match.group(3) or 0)
    if hours > 14 or minutes > 59:
        return None
    total = sign * (hours * 60 + minutes)
    if total < _UTC_OFFSET_MIN or total > _UTC_OFFSET_MAX:
        return None
    return total


def format_utc_offset(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    abs_m = abs(int(offset_minutes))
    hours, minutes = divmod(abs_m, 60)
    if minutes:
        return f"UTC{sign}{hours}:{minutes:02d}"
    return f"UTC{sign}{hours}"


def offset_minutes_to_tzinfo(offset_minutes: int) -> timezone:
    return timezone(timedelta(minutes=int(offset_minutes)))


def offset_minutes_to_iana(offset_minutes: int) -> str:
    """Fixed-offset IANA name for Helix (Etc/GMT signs are inverted vs UTC)."""
    mins = int(offset_minutes)
    if mins % 60 != 0:
        return "Etc/UTC"
    hours = mins // 60
    if hours == 0:
        return "Etc/UTC"
    if hours > 0:
        return f"Etc/GMT-{hours}"
    return f"Etc/GMT+{-hours}"


def _user_schedule_tz(db: Database, user_id: int) -> timezone:
    offset = db.get_schedule_utc_offset_minutes(user_id)
    if offset is None:
        return SCHEDULE_TZ
    return offset_minutes_to_tzinfo(offset)


def _sched_states():
    from bot import (
        STREAM_SCHEDULE_CONFIRM,
        STREAM_SCHEDULE_DURATION,
        STREAM_SCHEDULE_FIX_DAY,
        STREAM_SCHEDULE_FIX_GAME,
        STREAM_SCHEDULE_FIX_SLOTS,
        STREAM_SCHEDULE_FIX_TIME,
        STREAM_SCHEDULE_GAME,
        STREAM_SCHEDULE_MODE,
        STREAM_SCHEDULE_MORE,
        STREAM_SCHEDULE_PUBLISH,
        STREAM_SCHEDULE_TIME,
        STREAM_SCHEDULE_TZ,
        STREAM_SCHEDULE_VACATION,
        STREAM_SCHEDULE_VACATION_AUTO,
    )

    return {
        "STREAM_SCHEDULE_CONFIRM": STREAM_SCHEDULE_CONFIRM,
        "STREAM_SCHEDULE_DURATION": STREAM_SCHEDULE_DURATION,
        "STREAM_SCHEDULE_FIX_DAY": STREAM_SCHEDULE_FIX_DAY,
        "STREAM_SCHEDULE_FIX_GAME": STREAM_SCHEDULE_FIX_GAME,
        "STREAM_SCHEDULE_FIX_SLOTS": STREAM_SCHEDULE_FIX_SLOTS,
        "STREAM_SCHEDULE_FIX_TIME": STREAM_SCHEDULE_FIX_TIME,
        "STREAM_SCHEDULE_GAME": STREAM_SCHEDULE_GAME,
        "STREAM_SCHEDULE_MODE": STREAM_SCHEDULE_MODE,
        "STREAM_SCHEDULE_MORE": STREAM_SCHEDULE_MORE,
        "STREAM_SCHEDULE_PUBLISH": STREAM_SCHEDULE_PUBLISH,
        "STREAM_SCHEDULE_TIME": STREAM_SCHEDULE_TIME,
        "STREAM_SCHEDULE_TZ": STREAM_SCHEDULE_TZ,
        "STREAM_SCHEDULE_VACATION": STREAM_SCHEDULE_VACATION,
        "STREAM_SCHEDULE_VACATION_AUTO": STREAM_SCHEDULE_VACATION_AUTO,
    }


_SCHEDULE_FIX_DAY_BETA_ID = "schedule-fix-day"


def _next_week_dates(today: date) -> list[date]:
    days_until_monday = (7 - today.weekday()) % 7
    if days_until_monday == 0:
        days_until_monday = 7
    monday = today + timedelta(days=days_until_monday)
    return [monday + timedelta(days=i) for i in range(7)]


def _remaining_week_dates(today: date) -> list[date]:
    """Mon–Sun of the week containing `today`, from `today` through Sunday."""
    monday = today - timedelta(days=today.weekday())
    return [
        monday + timedelta(days=i)
        for i in range(7)
        if monday + timedelta(days=i) >= today
    ]


def _parse_stream_time(raw: str) -> str | None:
    match = _STREAM_TIME_PATTERN.match(raw.strip())
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def parse_stream_schedule_slots(
    raw: str,
) -> list[tuple[str, str, str]] | None:
    """Parse lines like '15:30 Deponia' / '15:30 Deponia | Desc'.

    Returns [(time, game, description), ...] or None if invalid.
    Text after `|` is the Twitch schedule title (Описание); before is the category.
    """
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if not lines:
        return None
    out: list[tuple[str, str, str]] = []
    for line in lines:
        match = _STREAM_SLOT_LINE_PATTERN.match(line)
        if not match:
            return None
        hour = int(match.group(1))
        minute = int(match.group(2))
        rest = match.group(3).strip()
        if "|" in rest:
            game, description = rest.split("|", 1)
            game = game.strip()
            description = description.strip()
        else:
            game = rest
            description = ""
        if hour > 23 or minute > 59 or not game:
            return None
        out.append((f"{hour:02d}:{minute:02d}", game, description))
    return out


def _slot_minutes_of_day(time_str: str) -> int:
    hour, minute = (int(x) for x in str(time_str).split(":", 1))
    return hour * 60 + minute


def clamp_schedule_slot_durations(
    slots: list[tuple[str, str]],
    duration_min: int,
) -> list[int]:
    """Per-slot duration, aligned with `slots` order.

    Same-day earlier slots are shortened so they end at the next slot start
    (Twitch rejects / deletes overlapping segments). Last slot of the day keeps
    the chosen duration.
    """
    chosen = max(1, int(duration_min))
    n = len(slots)
    if n == 0:
        return []
    out = [chosen] * n
    by_date: dict[str, list[tuple[int, int]]] = {}
    for idx, (day, time_str) in enumerate(slots):
        by_date.setdefault(str(day), []).append((idx, _slot_minutes_of_day(time_str)))
    for group in by_date.values():
        group.sort(key=lambda item: item[1])
        for i, (idx, start) in enumerate(group):
            if i + 1 >= len(group):
                continue
            gap = group[i + 1][1] - start
            out[idx] = max(1, min(chosen, gap)) if gap > 0 else 1
    return out


def _stream_schedule_show_finish(context: ContextTypes.DEFAULT_TYPE) -> bool:
    dates = context.user_data.get("stream_schedule_dates", [])
    index = int(context.user_data.get("stream_schedule_index", 0))
    return index >= 1 and index < len(dates) - 1


def _init_stream_schedule(
    context: ContextTypes.DEFAULT_TYPE, *, local_tz: timezone | None = None
) -> None:
    tz = local_tz or SCHEDULE_TZ
    today = datetime.now(tz).date()
    context.user_data["stream_schedule_dates"] = _next_week_dates(today)
    context.user_data["stream_schedule_index"] = 0
    context.user_data["stream_schedule_entries"] = []


def _owner_schedule_broadcaster_id(db: Database, user_id: int) -> str:
    sync = db.get_twitch_sync(user_id)
    if sync and sync.twitch_user_id:
        return str(sync.twitch_user_id)
    stored = db.get_schedule_twitch_user_id(user_id)
    if stored:
        return stored
    status = db.get_premium_status(user_id)
    prem_id = str(getattr(status, "twitch_user_id", "") or "")
    if prem_id:
        return prem_id
    whisper = db.get_whisper_alert(user_id)
    if whisper and whisper.twitch_user_id:
        return str(whisper.twitch_user_id)
    return ""


def _local_vacation_marked(db: Database, user_id: int) -> bool:
    """True when this bot previously enabled vacation (local markers)."""
    if db.get_vacation_ends_at(user_id):
        return True
    if db.get_vacation_auto_exit_at(user_id):
        return True
    return False


async def _owner_vacation_active(
    db: Database, twitch: TwitchClient, user_id: int
) -> bool:
    local = _local_vacation_marked(db, user_id)
    broadcaster_id = _owner_schedule_broadcaster_id(db, user_id)
    if not broadcaster_id:
        return local
    try:
        schedule = await asyncio.to_thread(twitch.get_channel_schedule, broadcaster_id)
    except Exception:
        logger.exception("Vacation status check failed for user=%s", user_id)
        return local
    return TwitchClient.vacation_active(schedule.get("vacation")) or local


def _remember_schedule_broadcaster(
    db: Database,
    owner_id: int,
    twitch_user_id: str,
    refresh: str = "",
) -> None:
    """Keep Twitch id for later Helix schedule/vacation checks."""
    uid = (twitch_user_id or "").strip()
    if not uid:
        return
    db.set_schedule_twitch_user_id(owner_id, uid)
    if not refresh:
        return
    existing = db.get_twitch_sync(owner_id)
    if existing and existing.period_days > 0:
        db.update_twitch_sync_tokens(
            owner_id,
            refresh,
            last_sync_at=existing.last_sync_at
            or datetime.now(timezone.utc).isoformat(),
            next_sync_at=existing.next_sync_at,
        )
        return
    db.upsert_twitch_sync(
        owner_id=owner_id,
        twitch_user_id=uid,
        refresh_token=refresh,
        period_days=int(existing.period_days) if existing else 0,
        next_sync_at=(
            existing.next_sync_at
            if existing
            else datetime.now(timezone.utc).isoformat()
        ),
        last_sync_at=existing.last_sync_at if existing else None,
    )


async def _prompt_vacation_already_active(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]
    text = t("stream_schedule_vacation_already", lang)
    markup = stream_schedule_vacation_active_keyboard(lang)
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    return STREAM_SCHEDULE_MODE


async def _enter_vacation_mode(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    user_id = update.effective_user.id
    if await _owner_vacation_active(db, twitch, user_id):
        return await _prompt_vacation_already_active(update, context, lang)
    return await _prompt_vacation_start(update, context, lang)


async def _enter_skip_today(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """Queue Helix is_canceled for today's upcoming slots (Twitch «Skip»)."""
    user_id = update.effective_user.id
    _pending_schedule_skip_today(context.application)[user_id] = {"action": "skip_today"}
    context.user_data.clear()
    return await _start_schedule_publish_auth(update, context, user_id, lang)


def _schedule_segment_fields(seg: dict) -> tuple[str, str]:
    """Return (game/category name, description/title) from a Helix segment."""
    cat = seg.get("category")
    game = ""
    if isinstance(cat, dict):
        game = str(cat.get("name") or "").strip()
    title = str(seg.get("title") or "").strip()
    if not game:
        # Legacy / no category: whole title was stored as the game label.
        return title, ""
    if title and title != game:
        return game, title
    return game, ""


def _schedule_segment_game(seg: dict) -> str:
    game, description = _schedule_segment_fields(seg)
    return format_schedule_slot_label(game, description)


def _slots_from_segments(
    twitch: TwitchClient,
    segs: list[dict],
    *,
    allowed_days: set[date],
    local_tz: timezone,
) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for seg in segs:
        sid = str(seg.get("id") or "")
        if not sid or sid in seen:
            continue
        raw = seg.get("start_time") or ""
        try:
            local = twitch._parse_schedule_time(str(raw)).astimezone(local_tz)
        except Exception:
            continue
        day = local.date()
        if day not in allowed_days:
            continue
        seen.add(sid)
        game, description = _schedule_segment_fields(seg)
        out.append(
            {
                "id": sid,
                "date": day,
                "time": f"{local.hour:02d}:{local.minute:02d}",
                "game": game,
                "description": description,
                "is_recurring": bool(seg.get("is_recurring")),
            }
        )
    out.sort(
        key=lambda s: (str(s.get("date") or ""), str(s.get("time") or ""))
    )
    return out


def _slots_on_local_day(
    twitch: TwitchClient,
    broadcaster_id: str,
    day: date,
    *,
    local_tz: timezone | None = None,
) -> list[dict]:
    tz = local_tz or SCHEDULE_TZ
    day_start = datetime(day.year, day.month, day.day, 0, 0, tzinfo=tz)
    next_day = day + timedelta(days=1)
    day_end = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz)
    start_iso = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stop_iso = day_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    segs = twitch.get_schedule_segments(
        broadcaster_id, first=25, start_time=start_iso, stop_before=stop_iso
    )
    return _slots_from_segments(
        twitch, segs, allowed_days={day}, local_tz=tz
    )


def _today_skippable_segment_ids(
    twitch: TwitchClient,
    broadcaster_id: str,
    *,
    local_tz: timezone | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Segment ids for upcoming (not canceled) slots whose local start is today.

    Matches Creator Dashboard «Skip» / Helix ``is_canceled=true`` for each
    remaining occurrence today.
    """
    tz = local_tz or SCHEDULE_TZ
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    today = current.astimezone(tz).date()
    day_start = datetime(today.year, today.month, today.day, 0, 0, tzinfo=tz)
    next_day = today + timedelta(days=1)
    day_end = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz)
    start_iso = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stop_iso = day_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    segs = twitch.get_schedule_segments(
        broadcaster_id, first=25, start_time=start_iso, stop_before=stop_iso
    )
    out: list[str] = []
    seen: set[str] = set()
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        if seg.get("canceled_until"):
            continue
        sid = str(seg.get("id") or "").strip()
        if not sid or sid in seen:
            continue
        raw = seg.get("start_time") or ""
        try:
            start = twitch._parse_schedule_time(str(raw))
        except Exception:
            continue
        if start.astimezone(tz).date() != today:
            continue
        # Same as Twitch Skip: only future occurrences (not already live/past).
        if start <= current:
            continue
        seen.add(sid)
        out.append(sid)
    return out


def _slots_until_week_end(
    twitch: TwitchClient,
    broadcaster_id: str,
    *,
    local_tz: timezone | None = None,
) -> list[dict]:
    """Twitch schedule slots from today through Sunday (user local TZ)."""
    tz = local_tz or SCHEDULE_TZ
    today = datetime.now(tz).date()
    dates = _remaining_week_dates(today)
    if not dates:
        return []
    day_start = datetime(today.year, today.month, today.day, 0, 0, tzinfo=tz)
    week_end = dates[-1] + timedelta(days=1)
    day_end = datetime(week_end.year, week_end.month, week_end.day, 0, 0, tzinfo=tz)
    start_iso = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stop_iso = day_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    segs = twitch.get_schedule_segments(
        broadcaster_id, first=25, start_time=start_iso, stop_before=stop_iso
    )
    return _slots_from_segments(
        twitch, segs, allowed_days=set(dates), local_tz=tz
    )


def _mono_schedule_slot_line(line: str) -> str:
    """Monospace slot body; keep leading '- ' outside <code> (HTML parse mode)."""
    if line.startswith("- "):
        return f"- <code>{line[2:]}</code>"
    return f"<code>{line}</code>"


def _format_week_slots_preview(
    lang: str, slots: list[dict], *, on_vacation: bool = False
) -> str:
    if not slots:
        return ""
    header_key = (
        "stream_schedule_mode_week_slots_vacation"
        if on_vacation
        else "stream_schedule_mode_week_slots"
    )
    lines = [t(header_key, lang), ""]
    for slot in slots:
        # Date stays proportional; only time + game[/description] are monospace.
        time_s = slot.get("time") or ""
        label = format_schedule_slot_label(
            str(slot.get("game") or ""),
            str(slot.get("description") or ""),
        )
        game_s = html_escape(label)
        lines.append(
            f"- {format_stream_schedule_date(slot['date'], lang)} "
            f"<code>{time_s} {game_s}</code>"
        )
    return "\n".join(lines)


async def _stream_schedule_mode_text(
    db: Database,
    twitch: TwitchClient,
    user_id: int,
    lang: str,
) -> str:
    """Mode intro; appends remaining-week slots when Twitch id is known and slots exist."""
    text = t("stream_schedule_mode_intro", lang)
    broadcaster_id = _owner_schedule_broadcaster_id(db, user_id)
    if not broadcaster_id:
        return text
    on_vacation = await _owner_vacation_active(db, twitch, user_id)
    try:
        slots = await asyncio.to_thread(
            _slots_until_week_end,
            twitch,
            broadcaster_id,
            local_tz=_user_schedule_tz(db, user_id),
        )
    except Exception:
        logger.exception(
            "Failed to load week schedule preview for user=%s", user_id
        )
        return text
    preview = _format_week_slots_preview(
        lang, slots, on_vacation=on_vacation
    )
    if not preview:
        return text
    return f"{text}\n\n{preview}"


def _day_slots_view(context: ContextTypes.DEFAULT_TYPE) -> list[dict]:
    existing = list(context.user_data.get("stream_schedule_existing") or [])
    by_id: dict[str, dict] = {}
    for slot in existing:
        sid = str(slot.get("id") or "")
        if sid:
            by_id[sid] = dict(slot)
    for upd in context.user_data.get("stream_schedule_updates") or []:
        sid = str(upd.get("id") or "")
        if sid:
            by_id[sid] = {**by_id.get(sid, {}), **upd}
    slots = sorted(by_id.values(), key=lambda s: str(s.get("time") or ""))
    day = context.user_data.get("stream_schedule_fix_date")
    for entry in context.user_data.get("stream_schedule_entries") or []:
        if day is not None and entry.get("date") != day:
            continue
        slots.append(dict(entry))
    return slots


def _schedule_publish_error_text(exc: BaseException, date_raw: str, lang: str) -> str:
    from twitch import TwitchClient

    pretty = str(date_raw or "").strip()
    try:
        y, m, d = (int(x) for x in pretty.split("-", 2))
        pretty = format_stream_schedule_date(date(y, m, d), lang)
    except (TypeError, ValueError):
        pass
    detail = TwitchClient._schedule_error_detail(exc)
    raw = str(exc).lower()
    # Overlap before recurring-start: conflict copy must not look like FirstOccurrenceDate.
    if TwitchClient.is_overlapping_schedule(exc):
        key = "stream_schedule_err_overlap"
    elif TwitchClient.is_recurring_start_forbidden(exc):
        key = "stream_schedule_err_recurring_time"
    elif TwitchClient.is_one_off_schedule_forbidden(exc):
        key = "stream_schedule_err_one_off"
    elif "401" in raw or "unauthorized" in detail:
        key = "stream_schedule_err_auth"
    elif "404" in raw or "not found" in detail:
        key = "stream_schedule_err_not_found"
    else:
        key = "stream_schedule_err_generic"
    return t(key, lang, date=pretty)


def _vacation_user_error(exc: BaseException, lang: str) -> str:
    """Safe user-facing vacation error (HTTP status only — no exception text)."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) if resp is not None else None
    if status in (401, 403):
        return t("stream_schedule_vacation_auto_exit_no_scope", lang)
    if status == 404:
        return t("stream_schedule_vacation_not_found", lang)
    return t("stream_schedule_vacation_api_error", lang)


def _pending_schedule_preview(context: ContextTypes.DEFAULT_TYPE) -> list[dict]:
    items = list(context.user_data.get("stream_schedule_entries") or [])
    for upd in context.user_data.get("stream_schedule_updates") or []:
        items.append(
            {
                "date": upd["date"],
                "time": upd["time"],
                "game": upd.get("game") or "",
                "description": upd.get("description") or "",
            }
        )
    return items


def _pending_schedule_deletes(context: ContextTypes.DEFAULT_TYPE) -> list[str]:
    return list(context.user_data.get("stream_schedule_deletes") or [])


def _has_pending_schedule_changes(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(
        _pending_schedule_preview(context) or _pending_schedule_deletes(context)
    )


def _format_schedule_finish_text(context: ContextTypes.DEFAULT_TYPE, lang: str) -> str:
    items = _pending_schedule_preview(context)
    deletes = _pending_schedule_deletes(context)
    parts: list[str] = []
    if items:
        parts.append(format_stream_schedule_result(items, lang))
    if deletes:
        parts.append(t("stream_schedule_deleted_slots", lang, count=len(deletes)))
    return "\n".join(parts) if parts else "—"


def _remove_day_slot(context: ContextTypes.DEFAULT_TYPE, slot_id: str) -> None:
    sid = str(slot_id or "")
    if not sid:
        return
    existing = context.user_data.get("stream_schedule_existing") or []
    context.user_data["stream_schedule_existing"] = [
        s for s in existing if str(s.get("id") or "") != sid
    ]
    updates = context.user_data.get("stream_schedule_updates") or []
    context.user_data["stream_schedule_updates"] = [
        u for u in updates if str(u.get("id") or "") != sid
    ]
    deletes: list[str] = context.user_data.setdefault("stream_schedule_deletes", [])
    if sid not in deletes:
        deletes.append(sid)


async def _prompt_stream_schedule_game(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_GAME = _st["STREAM_SCHEDULE_GAME"]

    dates: list[date] = context.user_data["stream_schedule_dates"]
    index = int(context.user_data["stream_schedule_index"])
    current_date = dates[index]
    message = t(
        "stream_schedule_slots_prompt",
        lang,
        date=format_stream_schedule_prompt_date(current_date, lang),
    )
    keyboard = stream_schedule_day_keyboard(
        lang, show_finish=_stream_schedule_show_finish(context)
    )
    chat_id = reply_chat_id(update)
    if update.callback_query:
        await _dismiss_schedule_callback(context.bot, update.callback_query)
        await context.bot.send_message(chat_id, message, reply_markup=keyboard)
    else:
        await update.effective_message.reply_text(message, reply_markup=keyboard)
    # Inline day keyboard alone does not carry reply Cancel — pulse wizard menu.
    await _pulse_wizard_keyboard(context.bot, chat_id, lang, back=False)
    return STREAM_SCHEDULE_GAME


async def _prompt_publish_on_twitch(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_PUBLISH = _st["STREAM_SCHEDULE_PUBLISH"]
    chat_id = reply_chat_id(update)
    user_id = update.effective_user.id
    await context.bot.send_message(
        chat_id,
        t("stream_schedule_publish_prompt", lang),
        reply_markup=stream_schedule_publish_keyboard(lang),
    )
    # Inline Yes/No only — keep reply menu visible in private chat.
    await _pulse_reply_keyboard(context.bot, chat_id, _menu(lang, user_id))
    return STREAM_SCHEDULE_PUBLISH


async def _prompt_schedule_tz(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    resume: str,
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_TZ = _st["STREAM_SCHEDULE_TZ"]
    user_id = update.effective_user.id
    db: Database = context.application.bot_data["db"]
    context.user_data["stream_schedule_tz_resume"] = resume
    current = db.get_schedule_utc_offset_minutes(user_id)
    if current is None:
        text = t("stream_schedule_tz_prompt", lang)
    else:
        text = t(
            "stream_schedule_tz_prompt_current",
            lang,
            tz=format_utc_offset(current),
        )
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(text)
        except BadRequest:
            await context.bot.send_message(chat_id, text)
    else:
        await context.bot.send_message(chat_id, text)
    await _pulse_wizard_keyboard(context.bot, chat_id, lang, back=False)
    return STREAM_SCHEDULE_TZ


def _is_delete_only_schedule_publish(context: ContextTypes.DEFAULT_TYPE) -> bool:
    entries = context.user_data.get("stream_schedule_entries", [])
    updates = context.user_data.get("stream_schedule_updates", [])
    deletes = context.user_data.get("stream_schedule_deletes", [])
    return bool(deletes) and not entries and not updates


def _schedule_iso_date(value: date | str) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _is_twitch_partner_or_affiliate(user: dict | None) -> bool:
    kind = str((user or {}).get("broadcaster_type") or "").strip().lower()
    return kind in ("affiliate", "partner")


def deferred_schedule_at_iso(
    entries: list[dict], offset_minutes: int
) -> str | None:
    """UTC ISO of Monday 00:00 (user TZ) for the earliest entry date."""
    days: list[date] = []
    for item in entries:
        raw = str(item.get("date") or "")[:10]
        try:
            days.append(date.fromisoformat(raw))
        except ValueError:
            continue
    if not days:
        return None
    monday = min(days)
    local_tz = offset_minutes_to_tzinfo(int(offset_minutes))
    local_dt = datetime(monday.year, monday.month, monday.day, 0, 0, tzinfo=local_tz)
    return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _should_defer_week_schedule(
    *,
    clear_mode: str,
    entries: list,
    is_partner: bool,
) -> bool:
    """Non-P/A week clear-all: wait for Monday so recurring clear won't wipe this week."""
    return (
        not is_partner
        and clear_mode == "all"
        and bool(entries)
    )


async def _queue_schedule_publish_and_auth(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    lang: str,
    *,
    duration_min: int,
) -> int:
    entries = context.user_data.get("stream_schedule_entries", [])
    updates = context.user_data.get("stream_schedule_updates", [])
    deletes = context.user_data.get("stream_schedule_deletes", [])
    if not entries and not updates and not deletes:
        context.user_data.clear()
        chat_id = reply_chat_id(update)
        text = t("stream_schedule_publish_fail", lang, error="no data")
        query = update.callback_query
        if query:
            await _dismiss_schedule_callback(context.bot, query)
        await context.bot.send_message(
            chat_id, text, reply_markup=_menu(lang, user_id)
        )
        return ConversationHandler.END

    db: Database = context.application.bot_data["db"]
    clear_mode = context.user_data.get("stream_schedule_clear_mode", "all")
    offset_minutes = db.get_schedule_utc_offset_minutes(user_id)
    if offset_minutes is None:
        offset_minutes = int(SCHEDULE_TZ.utcoffset(None).total_seconds() // 60)

    _pending_schedule_publishes(context.application)[user_id] = {
        "entries": [
            {
                "date": _schedule_iso_date(e["date"]),
                "time": e["time"],
                "game": e["game"],
                "description": e.get("description") or "",
            }
            for e in entries
        ],
        "updates": [
            {
                "id": u["id"],
                "date": _schedule_iso_date(u["date"]),
                "time": u["time"],
                "game": u.get("game") or "",
                "description": u.get("description") or "",
                "is_recurring": bool(u.get("is_recurring")),
            }
            for u in updates
            if u.get("id")
        ],
        "deletes": [str(d) for d in deletes if d],
        "duration": duration_min,
        "clear_mode": clear_mode,
        "utc_offset_minutes": int(offset_minutes),
    }
    context.user_data.clear()
    return await _start_schedule_publish_auth(update, context, user_id, lang)


async def _prompt_duration_after_publish_yes(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_DURATION = _st["STREAM_SCHEDULE_DURATION"]
    user_id = update.effective_user.id
    text = t(
        (
            "stream_schedule_duration_prompt_keep"
            if context.user_data.get("stream_schedule_clear_mode") == "overlap"
            else "stream_schedule_duration_prompt"
        ),
        lang,
    )
    markup = stream_schedule_duration_keyboard(lang)
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    return STREAM_SCHEDULE_DURATION


async def _finish_stream_schedule(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    user_id = update.effective_user.id
    text = _format_schedule_finish_text(context, lang)
    chat_id = reply_chat_id(update)
    if update.callback_query:
        await _dismiss_schedule_callback(context.bot, update.callback_query)
    if not _has_pending_schedule_changes(context):
        context.user_data.clear()
        await context.bot.send_message(
            chat_id, text, reply_markup=_menu(lang, user_id)
        )
        return ConversationHandler.END
    if update.callback_query:
        await context.bot.send_message(chat_id, text)
    else:
        await update.effective_message.reply_text(text)
    return await _prompt_publish_on_twitch(update, context, lang)


async def _advance_stream_schedule_day(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    dates: list[date] = context.user_data["stream_schedule_dates"]
    index = int(context.user_data["stream_schedule_index"]) + 1
    context.user_data["stream_schedule_index"] = index
    context.user_data.pop("stream_schedule_game", None)
    if index >= len(dates):
        return await _finish_stream_schedule(update, context, lang)
    return await _prompt_stream_schedule_game(update, context, lang)



async def start_stream_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_CONFIRM = _st["STREAM_SCHEDULE_CONFIRM"]
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    context.user_data.clear()
    db: Database = context.application.bot_data["db"]
    if not beta_features.is_enabled(db, user_id, _SCHEDULE_FIX_DAY_BETA_ID):
        await update.effective_message.reply_text(
            t("stream_schedule_intro", lang),
            parse_mode=ParseMode.HTML,
        )
        await update.effective_message.reply_text(
            t("stream_schedule_confirm", lang),
            reply_markup=stream_schedule_confirm_keyboard(lang),
        )
        return STREAM_SCHEDULE_CONFIRM
    from request_progress import request_progress

    chat_id = reply_chat_id(update)
    # delay_s: don't pay sticker/draft cost when Twitch preview is already fast.
    async with request_progress(context.bot, chat_id, lang, delay_s=0.4):
        mode_text = await _stream_schedule_mode_text(
            db,
            context.application.bot_data["twitch"],
            user_id,
            lang,
        )
    await update.effective_message.reply_text(
        mode_text,
        parse_mode=ParseMode.HTML,
        reply_markup=stream_schedule_mode_keyboard(lang),
    )
    return STREAM_SCHEDULE_MODE


async def stream_schedule_tz_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    resume = (query.data or "").rsplit(":", 1)[-1]
    if resume not in ("mode", "confirm"):
        resume = "mode"
    return await _prompt_schedule_tz(update, context, lang, resume=resume)


async def stream_schedule_tz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_CONFIRM = _st["STREAM_SCHEDULE_CONFIRM"]
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]
    STREAM_SCHEDULE_TZ = _st["STREAM_SCHEDULE_TZ"]

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        context.user_data.clear()
        await update.effective_message.reply_text(
            t("menu_main", lang), reply_markup=_menu(lang, user_id)
        )
        return ConversationHandler.END
    offset = parse_utc_offset_text(raw)
    if offset is None:
        await update.effective_message.reply_text(t("stream_schedule_tz_invalid", lang))
        return STREAM_SCHEDULE_TZ

    db: Database = context.application.bot_data["db"]
    db.set_schedule_utc_offset_minutes(user_id, offset)
    label = format_utc_offset(offset)
    await update.effective_message.reply_text(
        t("stream_schedule_tz_saved", lang, tz=label)
    )
    resume = context.user_data.pop("stream_schedule_tz_resume", "mode")
    if resume == "publish_prompt":
        return await _prompt_publish_on_twitch(update, context, lang)
    if resume == "duration":
        if _is_delete_only_schedule_publish(context):
            return await _queue_schedule_publish_and_auth(
                update,
                context,
                user_id,
                lang,
                duration_min=_SCHEDULE_DEFAULT_DURATION_MIN,
            )
        return await _prompt_duration_after_publish_yes(update, context, lang)
    if resume == "vacation":
        return await _enter_vacation_mode(update, context, lang)
    if resume == "skip_today":
        return await _enter_skip_today(update, context, lang)
    if resume == "confirm":
        await update.effective_message.reply_text(
            t("stream_schedule_confirm", lang),
            reply_markup=stream_schedule_confirm_keyboard(lang),
        )
        return STREAM_SCHEDULE_CONFIRM
    from request_progress import request_progress

    chat_id = reply_chat_id(update)
    async with request_progress(context.bot, chat_id, lang, delay_s=0.4):
        mode_text = await _stream_schedule_mode_text(
            db,
            context.application.bot_data["twitch"],
            user_id,
            lang,
        )
    await update.effective_message.reply_text(
        mode_text,
        parse_mode=ParseMode.HTML,
        reply_markup=stream_schedule_mode_keyboard(lang),
    )
    return STREAM_SCHEDULE_MODE


async def _require_schedule_publish(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    source: str,
) -> bool:
    """True if user may edit Twitch schedule. Otherwise shows Premium gate and ends."""
    db: Database = context.application.bot_data["db"]
    if await prem.has_feature(context.bot, db, user_id, "schedule_publish"):
        return True
    from premium_handlers import send_premium_screen

    context.user_data.clear()
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
        except BadRequest:
            pass
    await send_premium_screen(
        context.bot,
        user_id,
        lang,
        db,
        update=update,
        context=context,
        source=source,
        feature="schedule_publish",
    )
    return False


async def stream_schedule_mode_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_FIX_DAY = _st["STREAM_SCHEDULE_FIX_DAY"]

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    mode = (query.data or "").split(":")[-1]
    if mode == "week":
        return await _begin_week_schedule(update, context, lang)
    if mode in ("day", "vacation", "skip_today"):
        if not await _require_schedule_publish(
            update,
            context,
            user_id=user_id,
            lang=lang,
            source=f"schedule_mode_{mode}",
        ):
            return ConversationHandler.END
    if mode == "vacation":
        db: Database = context.application.bot_data["db"]
        if db.get_schedule_utc_offset_minutes(user_id) is None:
            return await _prompt_schedule_tz(update, context, lang, resume="vacation")
        return await _enter_vacation_mode(update, context, lang)
    if mode == "skip_today":
        db: Database = context.application.bot_data["db"]
        if db.get_schedule_utc_offset_minutes(user_id) is None:
            return await _prompt_schedule_tz(update, context, lang, resume="skip_today")
        return await _enter_skip_today(update, context, lang)

    # Day fix mode — remaining days of the current week (Mon–Sun), including today.
    db = context.application.bot_data["db"]
    local_tz = _user_schedule_tz(db, user_id)
    today = datetime.now(local_tz).date()
    dates = _remaining_week_dates(today)
    context.user_data["stream_schedule_fix_dates"] = dates
    await query.edit_message_text(
        t("stream_schedule_fix_day_prompt", lang),
        reply_markup=stream_schedule_fix_day_keyboard(lang, dates),
    )
    return STREAM_SCHEDULE_FIX_DAY


async def _occupied_slots_text(lang: str, day_date: date, slots: list[dict]) -> str:
    header_date = format_stream_schedule_prompt_date(day_date, lang)
    if not slots:
        return t("stream_schedule_occupied_empty", lang, date=header_date)
    lines = [t("stream_schedule_occupied_header", lang, date=header_date), ""]
    for slot in slots:
        label = format_schedule_slot_label(
            str(slot.get("game") or ""),
            str(slot.get("description") or ""),
        )
        lines.append(
            _mono_schedule_slot_line(
                t(
                    "stream_schedule_occupied_line",
                    lang,
                    time=slot.get("time") or "",
                    game=html_escape(label),
                )
            )
        )
    return "\n".join(lines)


async def _show_day_slots(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_CONFIRM = _st["STREAM_SCHEDULE_CONFIRM"]
    STREAM_SCHEDULE_DURATION = _st["STREAM_SCHEDULE_DURATION"]
    STREAM_SCHEDULE_FIX_DAY = _st["STREAM_SCHEDULE_FIX_DAY"]
    STREAM_SCHEDULE_FIX_GAME = _st["STREAM_SCHEDULE_FIX_GAME"]
    STREAM_SCHEDULE_FIX_SLOTS = _st["STREAM_SCHEDULE_FIX_SLOTS"]
    STREAM_SCHEDULE_FIX_TIME = _st["STREAM_SCHEDULE_FIX_TIME"]
    STREAM_SCHEDULE_GAME = _st["STREAM_SCHEDULE_GAME"]
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]
    STREAM_SCHEDULE_MORE = _st["STREAM_SCHEDULE_MORE"]
    STREAM_SCHEDULE_PUBLISH = _st["STREAM_SCHEDULE_PUBLISH"]
    STREAM_SCHEDULE_TIME = _st["STREAM_SCHEDULE_TIME"]

    user_id = update.effective_user.id
    day_date: date = context.user_data["stream_schedule_fix_date"]
    slots = _day_slots_view(context)
    text = await _occupied_slots_text(lang, day_date, slots)
    markup = stream_schedule_occupied_keyboard(lang, slots)
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
        except BadRequest:
            await context.bot.send_message(
                chat_id, text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
    else:
        await context.bot.send_message(
            chat_id, text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    return STREAM_SCHEDULE_FIX_SLOTS


async def _prompt_stream_schedule_fix_game(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_FIX_GAME = _st["STREAM_SCHEDULE_FIX_GAME"]

    day_date: date = context.user_data["stream_schedule_fix_date"]
    context.user_data.pop("stream_schedule_fix_game", None)
    prompt_key = (
        "stream_schedule_slots_edit_prompt"
        if context.user_data.get("stream_schedule_edit_id")
        else "stream_schedule_slots_prompt"
    )
    text = t(
        prompt_key,
        lang,
        date=format_stream_schedule_prompt_date(day_date, lang),
    )
    query = update.callback_query
    chat_id = reply_chat_id(update)
    if query:
        await _dismiss_schedule_callback(context.bot, query)
    # Reply keyboard on lasting prompt (not a deleted ✓ carrier).
    await context.bot.send_message(
        chat_id,
        text,
        reply_markup=_wizard(lang, back=False),
    )
    return STREAM_SCHEDULE_FIX_GAME


async def stream_schedule_fix_day_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_CONFIRM = _st["STREAM_SCHEDULE_CONFIRM"]
    STREAM_SCHEDULE_DURATION = _st["STREAM_SCHEDULE_DURATION"]
    STREAM_SCHEDULE_FIX_DAY = _st["STREAM_SCHEDULE_FIX_DAY"]
    STREAM_SCHEDULE_FIX_GAME = _st["STREAM_SCHEDULE_FIX_GAME"]
    STREAM_SCHEDULE_FIX_SLOTS = _st["STREAM_SCHEDULE_FIX_SLOTS"]
    STREAM_SCHEDULE_FIX_TIME = _st["STREAM_SCHEDULE_FIX_TIME"]
    STREAM_SCHEDULE_GAME = _st["STREAM_SCHEDULE_GAME"]
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]
    STREAM_SCHEDULE_MORE = _st["STREAM_SCHEDULE_MORE"]
    STREAM_SCHEDULE_PUBLISH = _st["STREAM_SCHEDULE_PUBLISH"]
    STREAM_SCHEDULE_TIME = _st["STREAM_SCHEDULE_TIME"]

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    dates: list[date] = context.user_data.get("stream_schedule_fix_dates") or []
    try:
        idx = int((query.data or "").split(":")[-1])
    except ValueError:
        idx = -1
    if idx < 0 or idx >= len(dates):
        await query.edit_message_text(t("stream_schedule_fix_day_prompt", lang))
        return STREAM_SCHEDULE_FIX_DAY

    day_date = dates[idx]
    context.user_data["stream_schedule_fix_date"] = day_date
    context.user_data["stream_schedule_clear_mode"] = "overlap"
    context.user_data.setdefault("stream_schedule_entries", [])
    context.user_data.setdefault("stream_schedule_updates", [])
    context.user_data.setdefault("stream_schedule_deletes", [])
    context.user_data.pop("stream_schedule_edit_id", None)

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    broadcaster_id = _owner_schedule_broadcaster_id(db, user_id)
    existing: list[dict] = []
    if broadcaster_id:
        try:
            existing = await asyncio.to_thread(
                _slots_on_local_day,
                twitch,
                broadcaster_id,
                day_date,
                local_tz=_user_schedule_tz(db, user_id),
            )
        except Exception:
            logger.exception("Failed to load Twitch schedule slots for user=%s", user_id)
    context.user_data["stream_schedule_existing"] = existing
    return await _show_day_slots(update, context, lang)


async def stream_schedule_fix_add_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    context.user_data.pop("stream_schedule_edit_id", None)
    return await _prompt_stream_schedule_fix_game(update, context, lang)


async def stream_schedule_fix_edit_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    slots = _day_slots_view(context)
    try:
        idx = int((query.data or "").split(":")[-1])
    except ValueError:
        idx = -1
    if idx < 0 or idx >= len(slots) or not slots[idx].get("id"):
        return await _show_day_slots(update, context, lang)
    context.user_data["stream_schedule_edit_id"] = slots[idx]["id"]
    return await _prompt_stream_schedule_fix_game(update, context, lang)


async def stream_schedule_fix_delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    slots = _day_slots_view(context)
    try:
        idx = int((query.data or "").split(":")[-1])
    except ValueError:
        idx = -1
    if idx < 0 or idx >= len(slots) or not slots[idx].get("id"):
        return await _show_day_slots(update, context, lang)
    _remove_day_slot(context, str(slots[idx]["id"]))
    context.user_data.pop("stream_schedule_edit_id", None)
    return await _show_day_slots(update, context, lang)


async def stream_schedule_fix_slots_done_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    return await _finish_stream_schedule(update, context, lang)


async def stream_schedule_noop_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_CONFIRM = _st["STREAM_SCHEDULE_CONFIRM"]
    STREAM_SCHEDULE_DURATION = _st["STREAM_SCHEDULE_DURATION"]
    STREAM_SCHEDULE_FIX_DAY = _st["STREAM_SCHEDULE_FIX_DAY"]
    STREAM_SCHEDULE_FIX_GAME = _st["STREAM_SCHEDULE_FIX_GAME"]
    STREAM_SCHEDULE_FIX_SLOTS = _st["STREAM_SCHEDULE_FIX_SLOTS"]
    STREAM_SCHEDULE_FIX_TIME = _st["STREAM_SCHEDULE_FIX_TIME"]
    STREAM_SCHEDULE_GAME = _st["STREAM_SCHEDULE_GAME"]
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]
    STREAM_SCHEDULE_MORE = _st["STREAM_SCHEDULE_MORE"]
    STREAM_SCHEDULE_PUBLISH = _st["STREAM_SCHEDULE_PUBLISH"]
    STREAM_SCHEDULE_TIME = _st["STREAM_SCHEDULE_TIME"]

    await update.callback_query.answer()
    return STREAM_SCHEDULE_FIX_SLOTS


async def stream_schedule_confirm_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    confirmed = query.data.split(":")[-1] == "1"
    if not confirmed:
        context.user_data.clear()
        await _dismiss_schedule_callback(context.bot, query)
        await context.bot.send_message(
            reply_chat_id(update),
            t("cancelled", lang),
            reply_markup=_menu(lang, query.from_user.id),
        )
        return ConversationHandler.END
    _init_stream_schedule(
        context,
        local_tz=_user_schedule_tz(
            context.application.bot_data["db"], query.from_user.id
        ),
    )
    return await _prompt_stream_schedule_game(update, context, lang)


async def stream_schedule_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_GAME = _st["STREAM_SCHEDULE_GAME"]

    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if is_menu_button(text) or text in all_wizard_nav_buttons():
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return STREAM_SCHEDULE_GAME
    slots = parse_stream_schedule_slots(text)
    if not slots:
        await update.effective_message.reply_text(
            t("stream_schedule_slots_invalid", lang)
        )
        return STREAM_SCHEDULE_GAME
    dates: list[date] = context.user_data["stream_schedule_dates"]
    index = int(context.user_data["stream_schedule_index"])
    day_date = dates[index]
    entries: list[dict] = context.user_data.setdefault("stream_schedule_entries", [])
    for parsed_time, game_text, description in slots:
        entries.append(
            {
                "date": day_date,
                "time": parsed_time,
                "game": game_text,
                "description": description,
            }
        )
    return await _advance_stream_schedule_day(update, context, lang)


async def stream_schedule_fix_game(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_FIX_GAME = _st["STREAM_SCHEDULE_FIX_GAME"]

    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if is_menu_button(text) or text in all_wizard_nav_buttons():
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return STREAM_SCHEDULE_FIX_GAME
    edit_id = context.user_data.get("stream_schedule_edit_id")
    if edit_id and "\n" in text:
        await update.effective_message.reply_text(
            t("stream_schedule_slots_edit_one_line", lang)
        )
        return STREAM_SCHEDULE_FIX_GAME
    slots = parse_stream_schedule_slots(text)
    if not slots:
        await update.effective_message.reply_text(
            t(
                "stream_schedule_slots_edit_invalid"
                if edit_id
                else "stream_schedule_slots_invalid",
                lang,
            )
        )
        return STREAM_SCHEDULE_FIX_GAME
    if edit_id and len(slots) != 1:
        await update.effective_message.reply_text(
            t("stream_schedule_slots_edit_one_line", lang)
        )
        return STREAM_SCHEDULE_FIX_GAME
    day_date: date = context.user_data["stream_schedule_fix_date"]
    context.user_data.pop("stream_schedule_edit_id", None)
    first_time, first_game, first_description = slots[0]
    rest = slots[1:]
    if edit_id:
        updates: list[dict] = context.user_data.setdefault("stream_schedule_updates", [])
        was_recurring = False
        for slot in context.user_data.get("stream_schedule_existing") or []:
            if str(slot.get("id") or "") == str(edit_id):
                was_recurring = bool(slot.get("is_recurring"))
                break
        found = False
        for upd in updates:
            if upd.get("id") == edit_id:
                upd["date"] = day_date
                upd["time"] = first_time
                upd["game"] = first_game
                upd["description"] = first_description
                upd["is_recurring"] = was_recurring or bool(upd.get("is_recurring"))
                found = True
                break
        if not found:
            updates.append(
                {
                    "id": edit_id,
                    "date": day_date,
                    "time": first_time,
                    "game": first_game,
                    "description": first_description,
                    "is_recurring": was_recurring,
                }
            )
        return await _show_day_slots(update, context, lang)
    entries: list[dict] = context.user_data.setdefault("stream_schedule_entries", [])
    entries.append(
        {
            "date": day_date,
            "time": first_time,
            "game": first_game,
            "description": first_description,
        }
    )
    for parsed_time, game_text, description in rest:
        entries.append(
            {
                "date": day_date,
                "time": parsed_time,
                "game": game_text,
                "description": description,
            }
        )
    return await _show_day_slots(update, context, lang)


async def stream_schedule_skip_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    return await _advance_stream_schedule_day(update, context, lang)


async def stream_schedule_finish_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    context.user_data.pop("stream_schedule_game", None)
    return await _finish_stream_schedule(update, context, lang)


def _pending_schedule_publishes(application: Application) -> dict[int, dict]:
    return application.bot_data.setdefault("pending_schedule_publishes", {})


def _pending_schedule_vacations(application: Application) -> dict[int, dict]:
    return application.bot_data.setdefault("pending_schedule_vacations", {})


def _pending_schedule_skip_today(application: Application) -> dict[int, dict]:
    return application.bot_data.setdefault("pending_schedule_skip_today", {})


def _vacation_cal_date(offset: int) -> date:
    return datetime.now(SCHEDULE_TZ).date() + timedelta(days=int(offset))


def _vacation_bounds_utc(
    start_day: date, end_day: date, offset_minutes: int
) -> tuple[str, str, str]:
    local_tz = offset_minutes_to_tzinfo(offset_minutes)
    start_local = datetime(
        start_day.year, start_day.month, start_day.day, 0, 0, 0, tzinfo=local_tz
    )
    end_local = datetime(
        end_day.year, end_day.month, end_day.day, 23, 59, 59, tzinfo=local_tz
    )
    start_iso = start_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return start_iso, end_iso, offset_minutes_to_iana(offset_minutes)


async def _prompt_vacation_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_VACATION = _st["STREAM_SCHEDULE_VACATION"]
    context.user_data["vac_phase"] = "start"
    context.user_data["vac_schedule"] = {"date_offset": 0}
    text = t("stream_schedule_vacation_start_prompt", lang)
    markup = stream_schedule_vacation_month_keyboard(lang)
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    await _pulse_wizard_keyboard(context.bot, chat_id, lang, back=False)
    return STREAM_SCHEDULE_VACATION


async def _prompt_vacation_end(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_VACATION = _st["STREAM_SCHEDULE_VACATION"]
    context.user_data["vac_phase"] = "end"
    start_offset = int(context.user_data.get("vac_start_offset", 0))
    context.user_data["vac_schedule"] = {"date_offset": start_offset}
    text = t("stream_schedule_vacation_end_prompt", lang)
    markup = stream_schedule_vacation_month_keyboard(lang)
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    return STREAM_SCHEDULE_VACATION


async def _prompt_vacation_auto(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_VACATION_AUTO = _st["STREAM_SCHEDULE_VACATION_AUTO"]
    text = t("stream_schedule_vacation_auto_prompt", lang)
    markup = stream_schedule_vacation_auto_keyboard(lang)
    chat_id = reply_chat_id(update)
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    return STREAM_SCHEDULE_VACATION_AUTO


async def _begin_week_schedule(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    user_id = update.effective_user.id
    db: Database = context.application.bot_data["db"]
    _init_stream_schedule(context, local_tz=_user_schedule_tz(db, user_id))
    context.user_data["stream_schedule_clear_mode"] = "all"
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(t("stream_schedule_intro", lang))
        except BadRequest:
            pass
    return await _prompt_stream_schedule_game(update, context, lang)


async def stream_schedule_vacation_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_VACATION = _st["STREAM_SCHEDULE_VACATION"]

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    data = query.data or ""
    schedule = context.user_data.setdefault("vac_schedule", {"date_offset": 0})
    phase = context.user_data.get("vac_phase", "start")
    prompt_key = (
        "stream_schedule_vacation_end_prompt"
        if phase == "end"
        else "stream_schedule_vacation_start_prompt"
    )

    if data == "vac:calendar" or data == "vac:time":
        await query.edit_message_text(
            t(prompt_key, lang),
            reply_markup=stream_schedule_vacation_month_keyboard(lang),
        )
        return STREAM_SCHEDULE_VACATION
    if data == "vac:noop":
        return STREAM_SCHEDULE_VACATION
    if data.startswith("vac:month:"):
        raw = data.split(":", 2)[2]
        try:
            year_s, month_s = raw.split("-", 1)
            year, month = int(year_s), int(month_s)
        except ValueError:
            return STREAM_SCHEDULE_VACATION
        if not (1 <= month <= 12):
            return STREAM_SCHEDULE_VACATION
        month_label = format_schedule_month_label(year, month, lang)
        await query.edit_message_text(
            t("schedule_pick_day", lang, month=month_label),
            reply_markup=schedule_calendar_days_keyboard(
                lang, year, month, schedule, prefix="vac"
            ),
        )
        return STREAM_SCHEDULE_VACATION
    if data.startswith("vac:date:"):
        try:
            offset = int(data.split(":")[2])
        except ValueError:
            return STREAM_SCHEDULE_VACATION
        day = _vacation_cal_date(offset)
        if phase == "start":
            context.user_data["vac_start_offset"] = offset
            context.user_data["vac_start_date"] = day
            return await _prompt_vacation_end(update, context, lang)
        start_day: date = context.user_data.get("vac_start_date") or day
        if day < start_day:
            await query.edit_message_text(
                t("stream_schedule_vacation_end_before_start", lang),
                reply_markup=stream_schedule_vacation_month_keyboard(lang),
            )
            return STREAM_SCHEDULE_VACATION
        context.user_data["vac_end_offset"] = offset
        context.user_data["vac_end_date"] = day
        return await _prompt_vacation_auto(update, context, lang)
    return STREAM_SCHEDULE_VACATION


async def stream_schedule_vacation_manage_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    action = (query.data or "").rsplit(":", 1)[-1]
    if action == "fix":
        if not await _require_schedule_publish(
            update,
            context,
            user_id=user_id,
            lang=lang,
            source="schedule_vacation_fix",
        ):
            return ConversationHandler.END
        return await _prompt_vacation_start(update, context, lang)
    if action != "exit":
        return _sched_states()["STREAM_SCHEDULE_MODE"]

    if not await _require_schedule_publish(
        update,
        context,
        user_id=user_id,
        lang=lang,
        source="schedule_vacation_exit",
    ):
        return ConversationHandler.END

    _pending_schedule_vacations(context.application)[user_id] = {"action": "disable"}
    context.user_data.clear()
    return await _start_schedule_publish_auth(update, context, user_id, lang)


async def stream_schedule_vacation_auto_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    auto_exit = (query.data or "").split(":")[-1] == "1"
    start_day: date | None = context.user_data.get("vac_start_date")
    end_day: date | None = context.user_data.get("vac_end_date")
    if not isinstance(start_day, date) or not isinstance(end_day, date):
        context.user_data.clear()
        await _dismiss_schedule_callback(context.bot, query)
        await context.bot.send_message(
            reply_chat_id(update),
            t("stream_schedule_vacation_fail", lang, error="no dates"),
            reply_markup=_menu(lang, user_id),
        )
        return ConversationHandler.END

    db: Database = context.application.bot_data["db"]
    if not await _require_schedule_publish(
        update,
        context,
        user_id=user_id,
        lang=lang,
        source="schedule_vacation",
    ):
        return ConversationHandler.END

    offset_minutes = db.get_schedule_utc_offset_minutes(user_id)
    if offset_minutes is None:
        offset_minutes = int(SCHEDULE_TZ.utcoffset(None).total_seconds() // 60)
    start_iso, end_iso, tz_name = _vacation_bounds_utc(
        start_day, end_day, int(offset_minutes)
    )
    _pending_schedule_vacations(context.application)[user_id] = {
        "start_time": start_iso,
        "end_time": end_iso,
        "timezone": tz_name,
        "auto_exit": auto_exit,
        "start_date": start_day.isoformat(),
        "end_date": end_day.isoformat(),
    }
    context.user_data.clear()
    return await _start_schedule_publish_auth(update, context, user_id, lang)


async def stream_schedule_publish_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    _st = _sched_states()
    STREAM_SCHEDULE_CONFIRM = _st["STREAM_SCHEDULE_CONFIRM"]
    STREAM_SCHEDULE_DURATION = _st["STREAM_SCHEDULE_DURATION"]
    STREAM_SCHEDULE_FIX_DAY = _st["STREAM_SCHEDULE_FIX_DAY"]
    STREAM_SCHEDULE_FIX_GAME = _st["STREAM_SCHEDULE_FIX_GAME"]
    STREAM_SCHEDULE_FIX_SLOTS = _st["STREAM_SCHEDULE_FIX_SLOTS"]
    STREAM_SCHEDULE_FIX_TIME = _st["STREAM_SCHEDULE_FIX_TIME"]
    STREAM_SCHEDULE_GAME = _st["STREAM_SCHEDULE_GAME"]
    STREAM_SCHEDULE_MODE = _st["STREAM_SCHEDULE_MODE"]
    STREAM_SCHEDULE_MORE = _st["STREAM_SCHEDULE_MORE"]
    STREAM_SCHEDULE_PUBLISH = _st["STREAM_SCHEDULE_PUBLISH"]
    STREAM_SCHEDULE_TIME = _st["STREAM_SCHEDULE_TIME"]

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    publish = query.data.split(":")[-1] == "1"
    entries = context.user_data.get("stream_schedule_entries", [])
    updates = context.user_data.get("stream_schedule_updates", [])
    deletes = context.user_data.get("stream_schedule_deletes", [])
    if not publish or (not entries and not updates and not deletes):
        context.user_data.clear()
        await _dismiss_schedule_callback(context.bot, query)
        await context.bot.send_message(
            reply_chat_id(update),
            t("cancelled", lang) if not publish else "—",
            reply_markup=_menu(lang, user_id),
        )
        return ConversationHandler.END

    db: Database = context.application.bot_data["db"]
    if not await _require_schedule_publish(
        update,
        context,
        user_id=user_id,
        lang=lang,
        source="schedule_publish",
    ):
        return ConversationHandler.END

    if _is_delete_only_schedule_publish(context):
        return await _queue_schedule_publish_and_auth(
            update,
            context,
            user_id,
            lang,
            duration_min=_SCHEDULE_DEFAULT_DURATION_MIN,
        )
    if db.get_schedule_utc_offset_minutes(user_id) is None:
        return await _prompt_schedule_tz(update, context, lang, resume="duration")
    return await _prompt_duration_after_publish_yes(update, context, lang)


async def stream_schedule_duration_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    raw = (query.data or "").rsplit(":", 1)[-1]
    try:
        hours = int(raw)
    except ValueError:
        hours = 0
    duration_min = (
        _SCHEDULE_DEFAULT_DURATION_MIN if hours <= 0 else max(1, hours) * 60
    )
    db: Database = context.application.bot_data["db"]
    if db.get_schedule_utc_offset_minutes(user_id) is None:
        return await _prompt_schedule_tz(update, context, lang, resume="duration")
    return await _queue_schedule_publish_and_auth(
        update, context, user_id, lang, duration_min=duration_min
    )


async def _start_schedule_publish_auth(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    lang: str,
) -> int:
    from config import twitch_oauth_redirect_uri
    from health import create_pending_login_state
    from twitch import SCHEDULE_SCOPE, TwitchClient

    query = update.callback_query
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    sync = db.get_twitch_sync(user_id)
    if sync and sync.refresh_token:
        try:
            token_data = await asyncio.to_thread(
                twitch.refresh_user_token, sync.refresh_token
            )
            access = token_data.get("access_token") or ""
            refresh = token_data.get("refresh_token") or sync.refresh_token
            if access and await asyncio.to_thread(
                twitch.token_has_scope, access, SCHEDULE_SCOPE
            ):
                if refresh != sync.refresh_token:
                    db.update_twitch_sync_tokens(
                        user_id,
                        refresh,
                        last_sync_at=sync.last_sync_at
                        or datetime.now(timezone.utc).isoformat(),
                        next_sync_at=sync.next_sync_at,
                    )
                if query:
                    await _dismiss_schedule_callback(context.bot, query)
                await _complete_schedule_publish(
                    context.application,
                    user_id,
                    None,
                    {
                        "access_token": access,
                        "refresh_token": refresh or sync.refresh_token or "",
                        "twitch_user_id": sync.twitch_user_id,
                    },
                )
                return ConversationHandler.END
        except Exception:
            logger.exception(
                "Saved Twitch token unusable for schedule publish (user=%s)", user_id
            )

    chat_id = reply_chat_id(update)
    redirect_uri = twitch_oauth_redirect_uri()
    if not redirect_uri:
        text = t("stream_schedule_publish_auth_unavailable", lang)
        if query:
            await _dismiss_schedule_callback(context.bot, query)
        await context.bot.send_message(
            chat_id, text, reply_markup=_menu(lang, user_id)
        )
        return ConversationHandler.END

    state = create_pending_login_state(user_id, lang, purpose="schedule")
    url = twitch.build_authorize_url(
        redirect_uri=redirect_uri, state=state, force_verify=True
    )
    auth_text = with_oauth_legal(t("stream_schedule_publish_auth", lang), lang)
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton(t("stream_schedule_publish_auth_button", lang), url=url)]]
    )
    if query:
        await query.edit_message_text(auth_text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, auth_text, reply_markup=markup)
    return ConversationHandler.END


async def _complete_schedule_publish(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    from twitch import TwitchClient

    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    vacation = _pending_schedule_vacations(application).pop(owner_id, None)
    if vacation is not None:
        await _complete_schedule_vacation(
            application, owner_id, error, token_info, vacation
        )
        return
    skip_today = _pending_schedule_skip_today(application).pop(owner_id, None)
    if skip_today is not None:
        await _complete_schedule_skip_today(
            application, owner_id, error, token_info
        )
        return
    if error:
        await application.bot.send_message(
            owner_id,
            t("stream_schedule_publish_fail", lang, error=error),
            reply_markup=_menu(lang, owner_id),
        )
        return

    pending = _pending_schedule_publishes(application).pop(owner_id, None)
    prefer_recurring_sticky = False
    force_publish = False
    if isinstance(pending, list):
        # Legacy in-memory shape from older deploys
        entries, duration_min = pending, _SCHEDULE_DEFAULT_DURATION_MIN
        clear_mode = "all"
        updates: list[dict] = []
        deletes: list[str] = []
        offset_minutes = None
    elif isinstance(pending, dict):
        entries = pending.get("entries") or []
        updates = pending.get("updates") or []
        deletes = pending.get("deletes") or []
        duration_min = int(pending.get("duration") or _SCHEDULE_DEFAULT_DURATION_MIN)
        clear_mode = pending.get("clear_mode") or "all"
        offset_minutes = pending.get("utc_offset_minutes")
        prefer_recurring_sticky = bool(pending.get("prefer_recurring"))
        force_publish = bool(pending.get("force_publish"))
    else:
        entries, duration_min = [], _SCHEDULE_DEFAULT_DURATION_MIN
        clear_mode = "all"
        updates = []
        deletes = []
        offset_minutes = None
    if offset_minutes is None:
        offset_minutes = db.get_schedule_utc_offset_minutes(owner_id)
    if offset_minutes is None:
        offset_minutes = int(SCHEDULE_TZ.utcoffset(None).total_seconds() // 60)
    local_tz = offset_minutes_to_tzinfo(int(offset_minutes))
    tz_name = offset_minutes_to_iana(int(offset_minutes))
    if (not entries and not updates and not deletes) or not token_info:
        await application.bot.send_message(
            owner_id,
            t("stream_schedule_publish_fail", lang, error="no data"),
            reply_markup=_menu(lang, owner_id),
        )
        return

    access = token_info.get("access_token", "")
    twitch_user_id = token_info.get("twitch_user_id", "")
    refresh = token_info.get("refresh_token", "")
    twitch: TwitchClient = application.bot_data["twitch"]
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    apply_oauth_success_tokens(db, owner_id, token_info)
    await restore_after_twitch_oauth(
        application, owner_id, sync_follow_monitor=False
    )
    _remember_schedule_broadcaster(db, owner_id, twitch_user_id, refresh)

    helix_user = None
    try:
        helix_user = await asyncio.to_thread(twitch.get_token_user, access)
    except Exception:
        logger.exception(
            "Failed to load Twitch user for schedule partner check user=%s",
            owner_id,
        )
    is_partner = _is_twitch_partner_or_affiliate(helix_user)
    if not force_publish and _should_defer_week_schedule(
        clear_mode=str(clear_mode),
        entries=list(entries),
        is_partner=is_partner,
    ):
        at_iso = deferred_schedule_at_iso(list(entries), int(offset_minutes))
        sync = db.get_twitch_sync(owner_id)
        stored_refresh = refresh or (
            (sync.refresh_token if sync else "") or ""
        )
        if not at_iso or not stored_refresh:
            await application.bot.send_message(
                owner_id,
                t(
                    "stream_schedule_publish_fail",
                    lang,
                    error="no token" if not stored_refresh else "no date",
                ),
                reply_markup=_menu(lang, owner_id),
            )
            return
        if stored_refresh and not refresh:
            _remember_schedule_broadcaster(
                db, owner_id, twitch_user_id, stored_refresh
            )
        payload = {
            "entries": entries,
            "updates": updates,
            "deletes": deletes,
            "duration": duration_min,
            "clear_mode": clear_mode,
            "utc_offset_minutes": int(offset_minutes),
            "prefer_recurring": True,
            "force_publish": True,
        }
        db.upsert_user(owner_id)
        db.set_deferred_schedule_publish(owner_id, payload, at_iso)
        schedule_deferred_schedule_job(application.job_queue, owner_id, at_iso)
        await application.bot.send_message(
            owner_id,
            t("stream_schedule_publish_deferred", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return

    # clear/create briefly empties Helix days — do not treat that as user cancels.
    from schedule_cancel import refresh_schedule_day_snapshot, suppress_schedule_cancel

    suppress_schedule_cancel(application.bot_data, twitch_user_id)

    async def _clear_helix() -> None:
        if clear_mode in ("overlap", "none"):
            return
        try:
            unique_dates = {e.get("date") for e in entries if e.get("date")}
            if clear_mode == "day" and len(unique_dates) == 1:
                first = next(iter(unique_dates))
                y, m, d = (int(x) for x in str(first).split("-", 2))
                day_start_local = datetime(y, m, d, 0, 0, tzinfo=local_tz)
                day_start_iso = day_start_local.astimezone(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                logger.info(
                    "Schedule publish clear day broadcaster=%s", twitch_user_id
                )
                cleared = await asyncio.to_thread(
                    twitch.clear_schedule_for_day,
                    access,
                    twitch_user_id,
                    start_time=day_start_iso,
                )
            else:
                logger.info(
                    "Schedule publish clear all broadcaster=%s", twitch_user_id
                )
                cleared = await asyncio.to_thread(
                    twitch.clear_channel_schedule, access, twitch_user_id
                )
            logger.info(
                "Schedule publish clear done broadcaster=%s deleted=%s",
                twitch_user_id,
                cleared,
            )
        except Exception as exc:
            _log_schedule_clear_failed(type(exc).__name__)

    def _mutate_helix() -> tuple[int, list[str], bool]:
        """Sync Helix deletes/updates/creates — run via to_thread."""

        def _start_and_category(item: dict) -> tuple[str, str, str]:
            hour, minute = (int(x) for x in item["time"].split(":", 1))
            y, m, d = (int(x) for x in str(item["date"]).split("-", 2))
            local_dt = datetime(y, m, d, hour, minute, tzinfo=local_tz)
            start_iso = local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            game_text = str(item.get("game") or "").strip()
            description = str(item.get("description") or "").strip()
            # Twitch segment title = Описание; category from game name.
            title = description or game_text
            category_id = ""
            if game_text:
                try:
                    cats = twitch.search_categories(game_text)
                    if cats:
                        category_id = cats[0]["id"]
                except Exception:
                    pass
            return start_iso, title, category_id

        ok = 0
        errs: list[str] = []
        prefer_recurring = prefer_recurring_sticky or (not is_partner)
        used_recurring = prefer_recurring_sticky
        # Clamp shared duration so same-day siblings do not overlap. Include Helix
        # neighbors in overlap mode so a new earlier slot is shortened to the next
        # existing start (otherwise Twitch overlap replace would erase it).
        publish_items = list(updates) + list(entries)
        neighbor_keys: list[tuple[str, str]] = []
        if clear_mode == "overlap":
            skip_ids = {str(x) for x in deletes} | {
                str(u.get("id") or "") for u in updates if u.get("id")
            }

            def _as_date(raw: object) -> date | None:
                if isinstance(raw, date) and not isinstance(raw, datetime):
                    return raw
                try:
                    return date.fromisoformat(str(raw)[:10])
                except ValueError:
                    return None

            days: set[date] = set()
            for item in publish_items:
                d = _as_date(item.get("date"))
                if d is not None:
                    days.add(d)
            for day in sorted(days):
                try:
                    for slot in _slots_on_local_day(
                        twitch, twitch_user_id, day, local_tz=local_tz
                    ):
                        if str(slot.get("id") or "") in skip_ids:
                            continue
                        neighbor_keys.append(
                            (
                                str(slot.get("date") or day),
                                str(slot.get("time") or "0:00"),
                            )
                        )
                except Exception:
                    logger.exception(
                        "Failed to load Helix neighbors for schedule clamp user=%s day=%s",
                        owner_id,
                        day,
                    )
        clamp_slots = neighbor_keys + [
            (str(item.get("date") or ""), str(item.get("time") or "0:00"))
            for item in publish_items
        ]
        clamped_all = clamp_schedule_slot_durations(clamp_slots, duration_min)
        clamped = clamped_all[len(neighbor_keys) :]
        update_durations = clamped[: len(updates)]
        entry_durations = clamped[len(updates) :]
        for del_id in deletes:
            try:
                twitch.delete_schedule_segment(access, twitch_user_id, str(del_id))
                ok += 1
            except Exception as exc:
                errs.append(_schedule_publish_error_text(exc, "", lang))
        for upd, slot_duration in zip(updates, update_durations):
            start_iso, game_text, category_id = _start_and_category(upd)
            try:
                # Recurring / non-affiliate: Helix forbids PATCH start_time — replace.
                use_recurring = prefer_recurring or bool(upd.get("is_recurring"))
                _, recurring = twitch.update_schedule_segment_with_overlap_replace(
                    access,
                    twitch_user_id,
                    str(upd["id"]),
                    start_time=start_iso,
                    timezone=tz_name,
                    duration=slot_duration,
                    title=game_text or "",
                    category_id=category_id,
                    prefer_recurring=use_recurring,
                )
                if recurring:
                    prefer_recurring = True
                    used_recurring = True
                ok += 1
            except Exception as exc:
                errs.append(
                    _schedule_publish_error_text(exc, str(upd.get("date") or ""), lang)
                )
        for entry, slot_duration in zip(entries, entry_durations):
            start_iso, game_text, category_id = _start_and_category(entry)
            try:
                # Partner/Affiliate → one-off; else Twitch 403 → weekly recurring fallback.
                _, recurring = twitch.create_schedule_segment_with_fallback(
                    access,
                    twitch_user_id,
                    start_time=start_iso,
                    timezone=tz_name,
                    duration=slot_duration,
                    title=game_text or "",
                    category_id=category_id,
                    prefer_recurring=prefer_recurring,
                )
                if recurring:
                    prefer_recurring = True
                    used_recurring = True
                ok += 1
            except Exception as exc:
                errs.append(
                    _schedule_publish_error_text(
                        exc, str(entry.get("date") or ""), lang
                    )
                )
        return ok, errs, used_recurring

    from request_progress import request_progress

    logger.info(
        "Schedule publish mutate broadcaster=%s entries=%s updates=%s deletes=%s",
        twitch_user_id,
        len(entries),
        len(updates),
        len(deletes),
    )
    async with request_progress(application.bot, owner_id, lang):
        await _clear_helix()
        ok_count, errors, used_recurring_fallback = await asyncio.to_thread(
            _mutate_helix
        )
        try:
            await asyncio.to_thread(
                refresh_schedule_day_snapshot, db, twitch, twitch_user_id
            )
        except Exception:
            logger.exception(
                "Schedule day snapshot refresh failed after publish for %s",
                twitch_user_id,
            )
    logger.info(
        "Schedule publish mutate done broadcaster=%s ok=%s errors=%s",
        twitch_user_id,
        ok_count,
        len(errors),
    )

    total = len(entries) + len(updates) + len(deletes)
    if ok_count == total:
        key = (
            "stream_schedule_publish_ok_recurring"
            if used_recurring_fallback
            else "stream_schedule_publish_ok"
        )
        text = t(key, lang)
    elif ok_count > 0:
        text = t(
            "stream_schedule_publish_partial",
            lang,
            ok=ok_count,
            total=total,
            errors="\n".join(errors),
        )
    else:
        text = t("stream_schedule_publish_fail", lang, error="\n".join(errors))

    # apply_oauth_success_tokens / _remember_schedule_broadcaster already persist
    # the refresh — do not re-offer «Save authorization».
    await application.bot.send_message(
        owner_id, text, reply_markup=_menu(lang, owner_id)
    )


async def _complete_schedule_skip_today(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    """Cancel today's upcoming Helix segments (Creator Dashboard «Skip»)."""
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    fail_key = "stream_schedule_skip_today_fail"
    if error or not token_info:
        await application.bot.send_message(
            owner_id,
            t(fail_key, lang, error=error or "no token"),
            reply_markup=_menu(lang, owner_id),
        )
        return

    access = token_info.get("access_token", "")
    twitch_user_id = token_info.get("twitch_user_id", "")
    refresh = token_info.get("refresh_token", "")
    twitch: TwitchClient = application.bot_data["twitch"]
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    apply_oauth_success_tokens(db, owner_id, token_info)
    await restore_after_twitch_oauth(
        application, owner_id, sync_follow_monitor=False
    )
    _remember_schedule_broadcaster(db, owner_id, twitch_user_id, refresh)

    local_tz = _user_schedule_tz(db, owner_id)
    try:
        segment_ids = await asyncio.to_thread(
            _today_skippable_segment_ids,
            twitch,
            twitch_user_id,
            local_tz=local_tz,
        )
    except Exception as exc:
        logger.exception(
            "Failed to load today's schedule for skip (user=%s)", owner_id
        )
        await application.bot.send_message(
            owner_id,
            t(fail_key, lang, error=_vacation_user_error(exc, lang)),
            reply_markup=_menu(lang, owner_id),
        )
        return

    if not segment_ids:
        await application.bot.send_message(
            owner_id,
            t("stream_schedule_skip_today_none", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return

    canceled = 0
    last_exc: BaseException | None = None
    for sid in segment_ids:
        try:
            await asyncio.to_thread(
                twitch.update_schedule_segment,
                access,
                twitch_user_id,
                sid,
                is_canceled=True,
            )
            canceled += 1
        except Exception as exc:
            last_exc = exc
            logger.error(
                "Failed to skip schedule segment user=%s (%s)",
                owner_id,
                type(exc).__name__,
            )

    if canceled <= 0:
        await application.bot.send_message(
            owner_id,
            t(
                fail_key,
                lang,
                error=_vacation_user_error(last_exc, lang)
                if last_exc
                else t("stream_schedule_vacation_api_error", lang),
            ),
            reply_markup=_menu(lang, owner_id),
        )
        return

    if canceled == 1:
        text = t("stream_schedule_skip_today_ok", lang)
    else:
        text = t("stream_schedule_skip_today_ok_n", lang, count=canceled)
    await application.bot.send_message(
        owner_id, text, reply_markup=_menu(lang, owner_id)
    )


async def _complete_schedule_vacation(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
    vacation: dict,
) -> None:
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    disable = str(vacation.get("action") or "") == "disable"
    fail_key = (
        "stream_schedule_vacation_exit_fail"
        if disable
        else "stream_schedule_vacation_fail"
    )
    if error or not token_info:
        await application.bot.send_message(
            owner_id,
            t(fail_key, lang, error=error or "no token"),
            reply_markup=_menu(lang, owner_id),
        )
        return

    access = token_info.get("access_token", "")
    twitch_user_id = token_info.get("twitch_user_id", "")
    refresh = token_info.get("refresh_token", "")
    twitch: TwitchClient = application.bot_data["twitch"]
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    apply_oauth_success_tokens(db, owner_id, token_info)
    await restore_after_twitch_oauth(
        application, owner_id, sync_follow_monitor=False
    )
    try:
        if disable:
            await asyncio.to_thread(
                twitch.update_schedule_vacation,
                access,
                twitch_user_id,
                enabled=False,
            )
        else:
            await asyncio.to_thread(
                twitch.update_schedule_vacation,
                access,
                twitch_user_id,
                enabled=True,
                start_time=str(vacation.get("start_time") or ""),
                end_time=str(vacation.get("end_time") or ""),
                timezone=str(vacation.get("timezone") or "Etc/UTC"),
            )
    except Exception as exc:
        logger.error(
            "Failed to %s Twitch vacation (%s)",
            "disable" if disable else "enable",
            type(exc).__name__,
        )
        await application.bot.send_message(
            owner_id,
            t(fail_key, lang, error=_vacation_user_error(exc, lang)),
            reply_markup=_menu(lang, owner_id),
        )
        return

    if disable:
        _set_vacation_auto_exit_at(None, db, owner_id, None, application=application)
        db.set_vacation_ends_at(owner_id, None)
        # Token already persisted via apply_oauth_success_tokens above.
        await application.bot.send_message(
            owner_id,
            t("stream_schedule_vacation_manual_exit_ok", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return

    auto_exit = bool(vacation.get("auto_exit"))
    end_iso = str(vacation.get("end_time") or "")
    db.set_vacation_ends_at(owner_id, end_iso or None)
    _remember_schedule_broadcaster(db, owner_id, twitch_user_id, refresh)
    if auto_exit and end_iso:
        _set_vacation_auto_exit_at(
            None, db, owner_id, end_iso, application=application
        )
    else:
        _set_vacation_auto_exit_at(None, db, owner_id, None, application=application)

    def _vac_date_label(raw: str, fallback: str = "") -> str:
        try:
            return format_stream_schedule_date(date.fromisoformat(raw), lang)
        except ValueError:
            return raw or fallback

    start_label = _vac_date_label(str(vacation.get("start_date") or ""))
    if auto_exit:
        end_label = _vac_date_label(str(vacation.get("end_date") or ""), end_iso)
        text = t(
            "stream_schedule_vacation_ok_auto",
            lang,
            start_date=start_label,
            end_date=end_label,
        )
    else:
        text = t("stream_schedule_vacation_ok", lang, start_date=start_label)

    # Token already persisted — do not re-offer «Save authorization».
    await application.bot.send_message(
        owner_id, text, reply_markup=_menu(lang, owner_id)
    )


async def process_deferred_schedule_publish(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """One-shot: publish a week schedule deferred until Monday (non-P/A)."""
    from twitch import SCHEDULE_SCOPE

    job = context.job
    owner_id = int((getattr(job, "data", None) or {}).get("owner_id") or 0)
    if not owner_id:
        return

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    stored = db.get_deferred_schedule_publish(owner_id)
    db.clear_deferred_schedule_publish(owner_id)
    unschedule_deferred_schedule_job(context.application.job_queue, owner_id)
    if not stored:
        return
    payload, _at = stored
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE

    if not prem.has_feature_sync(db, owner_id, "schedule_publish"):
        try:
            await context.bot.send_message(
                owner_id,
                t(
                    "stream_schedule_publish_fail",
                    lang,
                    error=t("premium_gate_action_cancel", lang),
                ),
                reply_markup=_menu(lang, owner_id),
            )
        except Exception:
            logger.exception(
                "Failed to notify user=%s deferred schedule premium gate",
                owner_id,
            )
        return

    sync = db.get_twitch_sync(owner_id)
    if not sync or not sync.refresh_token:
        try:
            await context.bot.send_message(
                owner_id,
                t(
                    "stream_schedule_publish_fail",
                    lang,
                    error=t("stream_schedule_vacation_auto_exit_no_token", lang),
                ),
                reply_markup=_menu(lang, owner_id),
            )
        except Exception:
            logger.exception(
                "Failed to notify user=%s deferred schedule missing token",
                owner_id,
            )
        return

    try:
        token_data = await asyncio.to_thread(
            twitch.refresh_user_token, sync.refresh_token
        )
        access = token_data.get("access_token") or ""
        refresh = token_data.get("refresh_token") or sync.refresh_token
        if not access or not await asyncio.to_thread(
            twitch.token_has_scope, access, SCHEDULE_SCOPE
        ):
            await context.bot.send_message(
                owner_id,
                t(
                    "stream_schedule_publish_fail",
                    lang,
                    error=t("stream_schedule_vacation_auto_exit_no_scope", lang),
                ),
                reply_markup=_menu(lang, owner_id),
            )
            return
        if refresh != sync.refresh_token:
            db.update_twitch_sync_tokens(
                owner_id,
                refresh,
                last_sync_at=sync.last_sync_at
                or datetime.now(timezone.utc).isoformat(),
                next_sync_at=sync.next_sync_at,
            )
        queued = dict(payload) if isinstance(payload, dict) else {}
        queued["prefer_recurring"] = True
        queued["force_publish"] = True
        _pending_schedule_publishes(context.application)[owner_id] = queued
        await _complete_schedule_publish(
            context.application,
            owner_id,
            None,
            {
                "access_token": access,
                "refresh_token": refresh,
                "twitch_user_id": sync.twitch_user_id,
            },
        )
    except Exception:
        logger.exception("Deferred schedule publish failed for user=%s", owner_id)
        try:
            await context.bot.send_message(
                owner_id,
                t("stream_schedule_publish_fail", lang, error="token/helix"),
                reply_markup=_menu(lang, owner_id),
            )
        except Exception:
            logger.exception(
                "Failed to notify user=%s deferred schedule error", owner_id
            )


async def process_vacation_auto_exits(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Disable Twitch vacation when stored auto-exit time is due."""
    from twitch import SCHEDULE_SCOPE

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _fail(owner_id: int, lang: str, reason: str) -> None:
        _set_vacation_auto_exit_at(context, db, owner_id, None)
        try:
            await context.bot.send_message(
                owner_id,
                t("stream_schedule_vacation_auto_exit_fail", lang, error=reason),
                reply_markup=_menu(lang, owner_id),
            )
        except Exception:
            logger.exception(
                "Failed to notify user=%s about vacation auto-exit error", owner_id
            )

    for owner_id in db.get_due_vacation_auto_exits(now_iso):
        sync = db.get_twitch_sync(owner_id)
        lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
        if not sync or not sync.refresh_token:
            await _fail(
                owner_id, lang, t("stream_schedule_vacation_auto_exit_no_token", lang)
            )
            continue
        try:
            token_data = await asyncio.to_thread(
                twitch.refresh_user_token, sync.refresh_token
            )
            access = token_data.get("access_token") or ""
            refresh = token_data.get("refresh_token") or sync.refresh_token
            if not access or not await asyncio.to_thread(
                twitch.token_has_scope, access, SCHEDULE_SCOPE
            ):
                await _fail(
                    owner_id,
                    lang,
                    t("stream_schedule_vacation_auto_exit_no_scope", lang),
                )
                continue
            if refresh != sync.refresh_token:
                db.update_twitch_sync_tokens(
                    owner_id,
                    refresh,
                    last_sync_at=sync.last_sync_at
                    or datetime.now(timezone.utc).isoformat(),
                    next_sync_at=sync.next_sync_at,
                )
            await asyncio.to_thread(
                twitch.update_schedule_vacation,
                access,
                sync.twitch_user_id,
                enabled=False,
            )
            _set_vacation_auto_exit_at(context, db, owner_id, None)
            db.set_vacation_ends_at(owner_id, None)
            await context.bot.send_message(
                owner_id,
                t("stream_schedule_vacation_exit_ok", lang),
                reply_markup=_menu(lang, owner_id),
            )
        except Exception as exc:
            logger.error(
                "Vacation auto-exit failed (%s)",
                type(exc).__name__,
            )
            await _fail(owner_id, lang, _vacation_user_error(exc, lang))

    sync_vacation_auto_job(context.application.job_queue, db)


async def schedule_save_token_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    pending = context.application.bot_data.get("pending_schedule_tokens", {}).pop(user_id, None)
    if not pending:
        await query.edit_message_reply_markup(None)
        return
    db: Database = context.application.bot_data["db"]
    existing = db.get_twitch_sync(user_id)
    if existing and existing.period_days > 0:
        db.upsert_twitch_sync(
            owner_id=user_id,
            twitch_user_id=pending["twitch_user_id"],
            refresh_token=pending["refresh_token"],
            period_days=existing.period_days,
            next_sync_at=existing.next_sync_at,
            last_sync_at=existing.last_sync_at,
        )
    else:
        db.upsert_twitch_sync(
            owner_id=user_id,
            twitch_user_id=pending["twitch_user_id"],
            refresh_token=pending["refresh_token"],
            period_days=0,
            next_sync_at="9999-12-31T00:00:00+00:00",
        )
    await context.bot.send_message(
        reply_chat_id(update),
        t("stream_schedule_token_saved", lang),
        reply_markup=_menu(lang, user_id),
    )
    # Keep the publish/vacation result text; only drop the save-token button.
    try:
        await query.edit_message_reply_markup(None)
    except BadRequest:
        pass
