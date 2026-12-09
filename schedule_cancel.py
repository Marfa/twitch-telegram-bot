"""Detect Twitch schedule day cancellations (slots removed without replacement)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Reminder/cancel Helix polls only need the near horizon. Without a cutoff,
# recurring series expand to max_pages×25 segments (~40 Helix round-trips).
_SCHEDULE_REMINDER_POLL_DAYS = 2


def schedule_reminder_poll_stop_before(
    now: datetime | None = None,
    *,
    extra_minutes: int = 0,
) -> str:
    """Exclusive UTC ISO cutoff for schedule reminder/cancel Helix polls.

    Cancel detection is today-only; reminders need now→remind_before (may spill
    past local midnight). Two UTC days cover any broadcaster calendar today;
    ``extra_minutes`` extends for large remind windows.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    end = (
        current
        + timedelta(days=_SCHEDULE_REMINDER_POLL_DAYS)
        + timedelta(minutes=max(0, int(extra_minutes)))
    )
    return end.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_schedule_tz(tz_name: str | None) -> ZoneInfo:
    raw = (tz_name or "").strip() or "UTC"
    try:
        return ZoneInfo(raw)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _parse_start(raw: object) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def segment_day_key(start: datetime, tz: ZoneInfo) -> str:
    return start.astimezone(tz).date().isoformat()


def schedule_reminder_blocked_for_day(
    *,
    block_repeats: bool,
    last_day: str | None,
    segment_day: str,
) -> bool:
    """True when once-per-day is on and this stream day was already reminded."""
    if not block_repeats:
        return False
    day = (segment_day or "").strip()
    prev = (last_day or "").strip()
    return bool(day) and bool(prev) and prev == day


def segment_game_or_title(segment: dict[str, Any]) -> str:
    """Helix category name, or segment title when the category is unset.

    Schedule publish stores the user-facing label in ``title``; Twitch category
    is optional (search may miss custom names like «Вахта Хоррор»).
    """
    return segment_fields(segment)[0]


def segment_fields(segment: dict[str, Any]) -> tuple[str, str]:
    """Return ``(game, schedule_description)`` from Helix segment or flat snapshot.

    Twitch schedule Description is Helix ``title``. When publish used only
    ``HH:MM game`` (no ``| description``), title equals the category name —
    then description is empty so templates do not repeat ``{game}``.
    """
    category = segment.get("category") or {}
    game = ""
    if isinstance(category, dict):
        game = str(category.get("name") or "").strip()
    if not game:
        # Snapshots store flat "game" (no nested category).
        game = str(segment.get("game") or "").strip()
    title = str(segment.get("title") or "").strip()
    explicit = str(segment.get("description") or "").strip()
    if not game:
        # Legacy / no category: whole title was the game label.
        return title, ""
    if explicit and explicit != game:
        return game, explicit
    if title and title != game:
        return game, title
    return game, ""


def segment_description(segment: dict[str, Any]) -> str:
    """Twitch schedule Description for ``{schedule_description}`` (may be empty)."""
    return segment_fields(segment)[1]


def build_schedule_day_map(
    segments: list[dict[str, Any]],
    *,
    now: datetime,
    tz_name: str | None,
) -> dict[str, list[dict[str, str]]]:
    """Group active future segments by broadcaster calendar day.

    Canceled segments (`canceled_until`) are ignored. Past starts are ignored.
    """
    tz = resolve_schedule_tz(tz_name)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    out: dict[str, list[dict[str, str]]] = {}
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        if segment.get("canceled_until"):
            continue
        start = _parse_start(segment.get("start_time"))
        if start is None or start <= now:
            continue
        seg_id = str(segment.get("id") or "").strip()
        if not seg_id:
            continue
        title = str(segment.get("title") or "").strip()
        day = segment_day_key(start, tz)
        out.setdefault(day, []).append(
            {
                "id": seg_id,
                "start": start.isoformat(),
                "title": title,
                "game": segment_game_or_title(segment),
            }
        )
    for day in out:
        out[day].sort(key=lambda s: s["start"])
    return out


def find_emptied_schedule_days(
    previous: dict[str, list[dict[str, str]]] | None,
    current: dict[str, list[dict[str, str]]],
    *,
    now: datetime,
    tz_name: str | None = None,
) -> list[tuple[str, list[dict[str, str]]]]:
    """Today-only: local calendar day that had future slots and now has none.

    Future days (tomorrow+) are ignored even if emptied — cancel alerts are only
    for the current broadcaster day. Skips days whose earliest previously seen
    start is already <= now (stream started / scrolled into the past).
    """
    if not previous:
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_utc = now.astimezone(timezone.utc)
    tz = resolve_schedule_tz(tz_name)
    today_key = now_utc.astimezone(tz).date().isoformat()
    prev_segs = previous.get(today_key) or []
    if not prev_segs:
        return []
    if current.get(today_key):
        return []
    earliest: datetime | None = None
    for seg in prev_segs:
        start = _parse_start(seg.get("start"))
        if start is None:
            continue
        if earliest is None or start < earliest:
            earliest = start
    if earliest is None or earliest <= now_utc:
        return []
    return [(today_key, list(prev_segs))]


def prune_notified_days(days: list[str], *, keep_after: date) -> list[str]:
    """Drop notified day keys older than keep_after."""
    out: list[str] = []
    for raw in days:
        key = str(raw or "").strip()
        if not key:
            continue
        try:
            d = date.fromisoformat(key)
        except ValueError:
            continue
        if d >= keep_after:
            out.append(key)
    return out


def schedule_cancel_suppressed(
    bot_data: dict[str, Any] | None,
    twitch_user_id: str,
    *,
    now_ts: float | None = None,
) -> bool:
    """True while our own schedule publish is mutating Helix for this channel."""
    import time

    raw = (bot_data or {}).get("schedule_cancel_suppress_until") or {}
    if not isinstance(raw, dict):
        return False
    until = raw.get(str(twitch_user_id))
    try:
        until_f = float(until)
    except (TypeError, ValueError):
        return False
    return until_f > (time.time() if now_ts is None else float(now_ts))


def suppress_schedule_cancel(
    bot_data: dict[str, Any],
    twitch_user_id: str,
    *,
    seconds: float = 600.0,
) -> None:
    """Ignore emptied-day cancels until Helix settles after our own publish."""
    import time

    if not twitch_user_id:
        return
    bucket = bot_data.setdefault("schedule_cancel_suppress_until", {})
    if not isinstance(bucket, dict):
        bot_data["schedule_cancel_suppress_until"] = {}
        bucket = bot_data["schedule_cancel_suppress_until"]
    key = str(twitch_user_id)
    until = time.time() + max(30.0, float(seconds))
    prev = bucket.get(key)
    try:
        prev_f = float(prev) if prev is not None else 0.0
    except (TypeError, ValueError):
        prev_f = 0.0
    if until > prev_f:
        bucket[key] = until


def refresh_schedule_day_snapshot(
    db: Any,
    twitch: Any,
    twitch_user_id: str,
    *,
    now: datetime | None = None,
) -> None:
    """Replace cancel baseline from a fresh Helix read (no notifications)."""
    if not twitch_user_id:
        return
    current = now or datetime.now(timezone.utc)
    schedule = twitch.get_channel_schedule(
        str(twitch_user_id),
        stop_before=schedule_reminder_poll_stop_before(current),
    )
    days = build_schedule_day_map(
        schedule.get("segments") or [],
        now=current,
        tz_name=str(schedule.get("broadcaster_timezone") or "") or "UTC",
    )
    db.set_schedule_day_snapshot(str(twitch_user_id), days)
