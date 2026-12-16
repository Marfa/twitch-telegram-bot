from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from telegram.ext import Application, ContextTypes

import analytics
from bot_helpers import _BROADCAST_SEND_PAUSE, _send_dm_html
from db import Database
from i18n import (
    DEFAULT_LOCALE,
    SCHEDULE_TZ,
    SUPPORTED_LOCALES,
    dm_main_menu_keyboard,
    t,
)
from twitch import fetch_twitch_status_summary, twitch_status_fingerprint

logger = logging.getLogger(__name__)

TWITCH_STATUS_HOST = "status.twitch.com"
TWITCH_STATUS_PAGE_URL = f"https://{TWITCH_STATUS_HOST}/"
CURSOR_STATUS_HOST = "status.cursor.com"
CURSOR_STATUS_API_URL = f"https://{CURSOR_STATUS_HOST}/api/v2/status.json"
CURSOR_STATUS_PAGE_URL = f"https://{CURSOR_STATUS_HOST}/"
POLYLANE_STATUS_HOST = "polylanestatus.com"
POLYLANE_STATUS_API_URL = f"https://{POLYLANE_STATUS_HOST}/api/status/summary.json"
POLYLANE_STATUS_PAGE_URL = f"https://{POLYLANE_STATUS_HOST}/"
# Bot runtime uses api.polylane.com (issue poll); Console/MCP are out of scope.
POLYLANE_WATCHED_COMPONENTS = frozenset({"Polylane API"})
_POLYLANE_STATUS_RANK = {
    "operational": 0,
    "under_maintenance": 1,
    "degraded_performance": 2,
    "partial_outage": 3,
    "major_outage": 4,
}

_TWITCH_INDICATOR_KEYS = {
    "none": "twitch_indicator_none",
    "minor": "twitch_indicator_minor",
    "major": "twitch_indicator_major",
    "critical": "twitch_indicator_critical",
    "maintenance": "twitch_indicator_maintenance",
}
_TWITCH_COMPONENT_KEYS = {
    "operational": "twitch_comp_operational",
    "degraded_performance": "twitch_comp_degraded",
    "partial_outage": "twitch_comp_partial",
    "major_outage": "twitch_comp_major",
    "under_maintenance": "twitch_comp_maintenance",
}
_POSTHOG_OVERALL_KEYS = {
    "operational": "twitch_indicator_none",
    "degraded_performance": "twitch_indicator_minor",
    "partial_outage": "twitch_indicator_major",
    "major_outage": "twitch_indicator_critical",
    "under_maintenance": "twitch_indicator_maintenance",
}

def _twitch_status_label(lang: str, status: str) -> str:
    key = _TWITCH_COMPONENT_KEYS.get(status)
    if key:
        return t(key, lang)
    return status.replace("_", " ")


def _twitch_indicator_label(lang: str, indicator: str) -> str:
    key = _TWITCH_INDICATOR_KEYS.get(indicator)
    if key:
        return t(key, lang)
    return indicator


def _availability_status_footer(lang: str) -> str:
    return t(
        "broadcast_footer",
        lang,
        type=t("broadcast_type_availability", lang),
    )


def _format_twitch_status_message(lang: str, summary: dict) -> str:
    status = summary.get("status") or {}
    indicator = str(status.get("indicator") or "none")
    headline = _twitch_indicator_label(lang, indicator)
    lines = [
        t("twitch_status_title", lang),
        "",
        headline,
    ]
    affected = [
        comp
        for comp in summary.get("components") or []
        if isinstance(comp, dict)
        and not comp.get("group")
        and str(comp.get("status") or "operational") != "operational"
    ]
    if affected:
        lines.append("")
        lines.append(t("twitch_status_affected", lang))
        for comp in affected:
            name = html.escape(str(comp.get("name") or "?"))
            label = html.escape(_twitch_status_label(lang, str(comp.get("status") or "")))
            lines.append(f"• <b>{name}</b> — {label}")
    incidents = [
        inc for inc in summary.get("incidents") or [] if isinstance(inc, dict)
    ]
    if incidents:
        lines.append("")
        lines.append(t("twitch_status_incidents", lang))
        for inc in incidents:
            name = html.escape(str(inc.get("name") or "?").strip() or "?")
            lines.append(f"• {name}")
    lines.append("")
    lines.append(f'<a href="{TWITCH_STATUS_PAGE_URL}">{TWITCH_STATUS_PAGE_URL}</a>')
    lines.append("")
    lines.append(_availability_status_footer(lang))
    return "\n".join(lines)


def _statuspage_fingerprint_unhealthy(
    fingerprint: tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]],
    *,
    ok_indicator: str,
) -> bool:
    """True when Statuspage-style fingerprint is not fully healthy."""
    indicator, components, incidents = fingerprint
    if indicator != ok_indicator:
        return True
    if any(status != "operational" for _, status in components):
        return True
    return bool(incidents)


def _cursor_fingerprint_unhealthy(fingerprint: tuple[str, str]) -> bool:
    indicator, _description = fingerprint
    return indicator != "none"


def _should_notify_status_change(*, unhealthy: bool, alerted_down: bool) -> bool:
    """Send outages always; send recovery only after we already DM'd an outage."""
    if unhealthy:
        return True
    return alerted_down


async def check_twitch_status(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll status.twitch.com; notify availability opt-in users on changes."""
    try:
        summary = await asyncio.to_thread(fetch_twitch_status_summary)
        fingerprint = twitch_status_fingerprint(summary)
    except Exception as exc:
        logger.warning("Twitch status poll failed: %s", exc)
        return

    bot_data = context.application.bot_data
    previous = bot_data.get("twitch_status_fingerprint")
    bot_data["twitch_status_fingerprint"] = fingerprint
    if previous is None:
        # First poll after start — baseline only, no spam.
        return
    if fingerprint == previous:
        return

    unhealthy = _statuspage_fingerprint_unhealthy(fingerprint, ok_indicator="none")
    alerted_down = bool(bot_data.get("twitch_status_alerted_down"))
    if not _should_notify_status_change(
        unhealthy=unhealthy, alerted_down=alerted_down
    ):
        return

    db: Database = bot_data["db"]
    user_ids = db.get_availability_recipients()
    if not user_ids:
        return

    messages = {
        locale: _format_twitch_status_message(locale, summary)
        for locale in SUPPORTED_LOCALES
    }
    locale_rows = db.get_user_locales(user_ids)
    for uid in user_ids:
        locale = locale_rows.get(uid) or DEFAULT_LOCALE
        message = messages.get(locale) or messages[DEFAULT_LOCALE]
        await _send_dm_html(
            context.bot,
            db,
            uid,
            message,
            reply_markup=dm_main_menu_keyboard(locale),
            outbound_kind="twitch_status",
        )
        await asyncio.sleep(_BROADCAST_SEND_PAUSE)
    bot_data["twitch_status_alerted_down"] = unhealthy


def _format_posthog_status_message(lang: str, snapshot: dict) -> str:
    overall = str(snapshot.get("overall") or "operational")
    overall_key = _POSTHOG_OVERALL_KEYS.get(overall)
    headline = (
        t(overall_key, lang) if overall_key else _twitch_status_label(lang, overall)
    )
    lines = [
        t("posthog_status_title", lang),
        "",
        headline,
    ]
    affected = [
        comp
        for comp in snapshot.get("components") or []
        if isinstance(comp, dict)
        and str(comp.get("status") or "operational") != "operational"
    ]
    if affected:
        lines.append("")
        lines.append(t("twitch_status_affected", lang))
        for comp in affected:
            name = html.escape(str(comp.get("name") or "?"))
            label = html.escape(_twitch_status_label(lang, str(comp.get("status") or "")))
            lines.append(f"• <b>{name}</b> — {label}")
    incidents = [
        inc for inc in snapshot.get("incidents") or [] if isinstance(inc, dict)
    ]
    if incidents:
        lines.append("")
        lines.append(t("twitch_status_incidents", lang))
        for inc in incidents:
            name = html.escape(str(inc.get("name") or "?").strip() or "?")
            lines.append(f"• {name}")
    lines.append("")
    lines.append(
        f'<a href="{analytics.POSTHOG_US_STATUS_PAGE_URL}">'
        f"{analytics.POSTHOG_US_STATUS_PAGE_URL}</a>"
    )
    lines.append("")
    lines.append(_availability_status_footer(lang))
    return "\n".join(lines)


async def check_posthog_status(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll posthogstatus.com/us (App/Logs/Error Tracking/Destination Delivery)."""
    from config import ADMIN_USER_IDS

    try:
        summary = await asyncio.to_thread(analytics.fetch_posthog_status)
        fingerprint = analytics.posthog_us_fingerprint(summary)
    except Exception as exc:
        logger.warning("PostHog status poll failed: %s", exc)
        return

    bot_data = context.application.bot_data
    previous = bot_data.get("posthog_us_status_fingerprint")
    bot_data["posthog_us_status_fingerprint"] = fingerprint
    if previous is None:
        return
    if fingerprint == previous:
        return

    unhealthy = _statuspage_fingerprint_unhealthy(
        fingerprint, ok_indicator="operational"
    )
    alerted_down = bool(bot_data.get("posthog_us_status_alerted_down"))
    if not _should_notify_status_change(
        unhealthy=unhealthy, alerted_down=alerted_down
    ):
        return

    db: Database = bot_data["db"]
    avail = set(db.get_availability_recipients())
    user_ids = {uid for uid in ADMIN_USER_IDS if uid in avail}
    if not user_ids:
        return

    snapshot = analytics.posthog_us_snapshot(summary)
    messages = {
        locale: _format_posthog_status_message(locale, snapshot)
        for locale in SUPPORTED_LOCALES
    }
    locale_rows = db.get_user_locales(list(user_ids))
    for uid in user_ids:
        locale = locale_rows.get(uid) or DEFAULT_LOCALE
        message = messages.get(locale) or messages[DEFAULT_LOCALE]
        await _send_dm_html(
            context.bot,
            db,
            uid,
            message,
            reply_markup=dm_main_menu_keyboard(locale),
            disable_web_page_preview=True,
            outbound_kind="posthog_status",
        )
        await asyncio.sleep(_BROADCAST_SEND_PAUSE)
    bot_data["posthog_us_status_alerted_down"] = unhealthy


def _cursor_status_fingerprint(snapshot: dict) -> tuple[str, str]:
    status = snapshot.get("status") or {}
    indicator = str(status.get("indicator") or "none")
    description = str(status.get("description") or "").strip()
    return indicator, description


def _cursor_indicator_label(lang: str, indicator: str) -> str:
    key = _TWITCH_INDICATOR_KEYS.get(indicator)
    if key:
        return t(key, lang)
    return indicator


def _format_cursor_status_message(lang: str, snapshot: dict) -> str:
    status = snapshot.get("status") or {}
    indicator = str(status.get("indicator") or "none")
    description = str(status.get("description") or "").strip()
    headline = _cursor_indicator_label(lang, indicator)

    lines = [
        t("cursor_status_title", lang),
        "",
        headline,
    ]
    if description:
        lines.extend(["", html.escape(description)])
    lines.append("")
    lines.append(
        f'<a href="{CURSOR_STATUS_PAGE_URL}">{CURSOR_STATUS_PAGE_URL}</a>'
    )
    lines.append("")
    lines.append(_availability_status_footer(lang))
    return "\n".join(lines)


async def check_cursor_status(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll status.cursor.com; notify admins with availability alerts enabled."""
    from config import ADMIN_USER_IDS

    if not ADMIN_USER_IDS:
        return

    import urllib.request

    async def _fetch() -> dict[str, object]:
        req = urllib.request.Request(
            CURSOR_STATUS_API_URL,
            headers={"User-Agent": "twitch-telegram-bot/status-poll"},
        )

        def _read() -> dict[str, object]:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Cursor status payload is not an object")
            return data

        return await asyncio.to_thread(_read)

    try:
        snapshot = await _fetch()
        fingerprint = _cursor_status_fingerprint(snapshot)
    except Exception as exc:
        logger.warning("Cursor status poll failed: %s", exc)
        return

    bot_data = context.application.bot_data
    previous = bot_data.get("cursor_status_fingerprint")
    bot_data["cursor_status_fingerprint"] = fingerprint
    if previous is None or fingerprint == previous:
        # First poll after start — baseline only, no spam.
        return

    unhealthy = _cursor_fingerprint_unhealthy(fingerprint)
    alerted_down = bool(bot_data.get("cursor_status_alerted_down"))
    if not _should_notify_status_change(
        unhealthy=unhealthy, alerted_down=alerted_down
    ):
        return

    db: Database = bot_data["db"]
    avail = set(db.get_availability_recipients())
    user_ids = {uid for uid in ADMIN_USER_IDS if uid in avail}
    if not user_ids:
        return

    messages = {
        locale: _format_cursor_status_message(locale, snapshot)
        for locale in SUPPORTED_LOCALES
    }
    locale_rows = db.get_user_locales(list(user_ids))
    for uid in user_ids:
        locale = locale_rows.get(uid) or DEFAULT_LOCALE
        message = messages.get(locale) or messages[DEFAULT_LOCALE]
        await _send_dm_html(
            context.bot,
            db,
            uid,
            message,
            reply_markup=dm_main_menu_keyboard(locale),
            disable_web_page_preview=True,
            outbound_kind="cursor_status",
        )
        await asyncio.sleep(_BROADCAST_SEND_PAUSE)
    bot_data["cursor_status_alerted_down"] = unhealthy


def fetch_polylane_status() -> dict[str, Any]:
    """Fetch Polylane status JSON (polylanestatus.com / openstatus)."""
    import urllib.request

    req = urllib.request.Request(
        POLYLANE_STATUS_API_URL,
        headers={"User-Agent": "twitch-telegram-bot/status-poll"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Polylane status payload is not an object")
    return data


def _polylane_worst_status(statuses: list[str]) -> str:
    worst = "operational"
    worst_rank = 0
    for status in statuses:
        rank = _POLYLANE_STATUS_RANK.get(status, 0)
        if rank > worst_rank:
            worst = status
            worst_rank = rank
    return worst


def _polylane_incident_hits_watched(incident: dict[str, Any]) -> bool:
    """True when an incident clearly touches a watched Polylane component."""
    for affected in incident.get("affected_components") or []:
        if not isinstance(affected, dict):
            continue
        name = str(affected.get("name") or "").strip()
        if name in POLYLANE_WATCHED_COMPONENTS:
            return True
    blob = " ".join(
        str(incident.get(key) or "")
        for key in ("name", "title", "message", "body")
    )
    return any(name in blob for name in POLYLANE_WATCHED_COMPONENTS)


def polylane_watched_snapshot(summary: dict[str, Any]) -> dict[str, Any]:
    """Watched Polylane components only (API — bot issue poll)."""
    components: list[dict[str, Any]] = []
    for comp in summary.get("components") or []:
        if not isinstance(comp, dict):
            continue
        if str(comp.get("name") or "") not in POLYLANE_WATCHED_COMPONENTS:
            continue
        components.append(comp)
    incidents: list[dict[str, Any]] = []
    for incident in summary.get("incidents") or []:
        if isinstance(incident, dict) and _polylane_incident_hits_watched(incident):
            incidents.append(incident)
    overall = _polylane_worst_status(
        [str(comp.get("status") or "operational") for comp in components]
    )
    return {"overall": overall, "components": components, "incidents": incidents}


def polylane_watched_fingerprint(
    summary: dict[str, Any],
) -> tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    """Comparable watched-slice: overall, components, active incidents."""
    snapshot = polylane_watched_snapshot(summary)
    components = [
        (
            str(comp.get("name") or ""),
            str(comp.get("status") or "operational"),
        )
        for comp in snapshot["components"]
        if str(comp.get("name") or "").strip()
    ]
    components.sort(key=lambda item: item[0].lower())
    incidents = [
        (
            str(incident.get("id") or incident.get("name") or ""),
            str(incident.get("status") or ""),
        )
        for incident in snapshot["incidents"]
        if str(incident.get("id") or incident.get("name") or "").strip()
    ]
    incidents.sort(key=lambda item: item[0])
    return snapshot["overall"], tuple(components), tuple(incidents)


def _format_polylane_status_message(lang: str, snapshot: dict) -> str:
    overall = str(snapshot.get("overall") or "operational")
    overall_key = _POSTHOG_OVERALL_KEYS.get(overall)
    headline = (
        t(overall_key, lang) if overall_key else _twitch_status_label(lang, overall)
    )
    lines = [
        t("polylane_status_title", lang),
        "",
        headline,
    ]
    affected = [
        comp
        for comp in snapshot.get("components") or []
        if isinstance(comp, dict)
        and str(comp.get("status") or "operational") != "operational"
    ]
    if affected:
        lines.append("")
        lines.append(t("twitch_status_affected", lang))
        for comp in affected:
            name = html.escape(str(comp.get("name") or "?"))
            label = html.escape(_twitch_status_label(lang, str(comp.get("status") or "")))
            lines.append(f"• <b>{name}</b> — {label}")
    incidents = [
        inc for inc in snapshot.get("incidents") or [] if isinstance(inc, dict)
    ]
    if incidents:
        lines.append("")
        lines.append(t("twitch_status_incidents", lang))
        for inc in incidents:
            name = html.escape(
                str(inc.get("name") or inc.get("title") or "?").strip() or "?"
            )
            lines.append(f"• {name}")
    lines.append("")
    lines.append(
        f'<a href="{POLYLANE_STATUS_PAGE_URL}">{POLYLANE_STATUS_PAGE_URL}</a>'
    )
    lines.append("")
    lines.append(_availability_status_footer(lang))
    return "\n".join(lines)


async def check_polylane_status(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll polylanestatus.com (Polylane API only); admin ∩ availability."""
    from config import ADMIN_USER_IDS

    try:
        summary = await asyncio.to_thread(fetch_polylane_status)
        fingerprint = polylane_watched_fingerprint(summary)
    except Exception as exc:
        logger.warning("Polylane status poll failed: %s", exc)
        return

    bot_data = context.application.bot_data
    previous = bot_data.get("polylane_status_fingerprint")
    bot_data["polylane_status_fingerprint"] = fingerprint
    if previous is None:
        return
    if fingerprint == previous:
        return

    unhealthy = _statuspage_fingerprint_unhealthy(
        fingerprint, ok_indicator="operational"
    )
    alerted_down = bool(bot_data.get("polylane_status_alerted_down"))
    if not _should_notify_status_change(
        unhealthy=unhealthy, alerted_down=alerted_down
    ):
        return

    db: Database = bot_data["db"]
    avail = set(db.get_availability_recipients())
    user_ids = {uid for uid in ADMIN_USER_IDS if uid in avail}
    if not user_ids:
        return

    snapshot = polylane_watched_snapshot(summary)
    messages = {
        locale: _format_polylane_status_message(locale, snapshot)
        for locale in SUPPORTED_LOCALES
    }
    locale_rows = db.get_user_locales(list(user_ids))
    for uid in user_ids:
        locale = locale_rows.get(uid) or DEFAULT_LOCALE
        message = messages.get(locale) or messages[DEFAULT_LOCALE]
        await _send_dm_html(
            context.bot,
            db,
            uid,
            message,
            reply_markup=dm_main_menu_keyboard(locale),
            disable_web_page_preview=True,
            outbound_kind="polylane_status",
        )
        await asyncio.sleep(_BROADCAST_SEND_PAUSE)
    bot_data["polylane_status_alerted_down"] = unhealthy


def _seconds_until_next_weekly_report() -> float:
    now = datetime.now(SCHEDULE_TZ)
    # Next Monday 10:00 MSK
    days_ahead = (7 - now.weekday()) % 7
    target = now.replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(
        days=days_ahead
    )
    if target <= now:
        target += timedelta(days=7)
    return (target - now).total_seconds()


def _seconds_until_next_daily_stats() -> float:
    now = datetime.now(timezone.utc)
    target = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _seconds_until_next_premium_digest() -> float:
    """03:15 UTC — after daily_bot_stats (03:00)."""
    now = datetime.now(timezone.utc)
    target = now.replace(hour=3, minute=15, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


_ADMIN_GROWTH_SNAPSHOT_KEYS = ("weekly", "monthly")
_MONTH_NAMES_EN = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_MONTH_NAMES_RU = (
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)


def _delta_suffix(current: int, previous: int | None) -> str:
    """Parenthetical change vs previous mailing; empty when no prior snapshot."""
    if previous is None:
        return ""
    delta = current - previous
    if delta > 0:
        return f" (+{delta})"
    return f" ({delta})"


def _admin_growth_snapshot_path() -> Path:
    from config import DATABASE_PATH

    return Path(DATABASE_PATH).expanduser().resolve().parent / "admin_growth_snapshots.json"


def _read_raw_admin_growth_snapshots(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _normalize_growth_snapshot_row(row: object) -> dict[str, int] | None:
    """New format: users+trials. Legacy (pre-1bdc51d): count/paid/trials — keep trials only."""
    if not isinstance(row, dict):
        return None
    try:
        trials = int(row["trials"])
    except (KeyError, TypeError, ValueError):
        return None
    if "users" in row:
        try:
            return {"users": int(row["users"]), "trials": trials}
        except (TypeError, ValueError):
            return None
    # Legacy schema had no total-user baseline; trials_delta still works.
    if "count" in row or "paid" in row:
        return {"trials": trials}
    return None


def _load_admin_growth_snapshots(path: Path | None = None) -> dict[str, dict[str, int]]:
    path = path or _admin_growth_snapshot_path()
    raw = _read_raw_admin_growth_snapshots(path)
    out: dict[str, dict[str, int]] = {}
    for key in _ADMIN_GROWTH_SNAPSHOT_KEYS:
        normalized = _normalize_growth_snapshot_row(raw.get(key))
        if normalized is not None:
            out[key] = normalized
    return out


def _save_admin_growth_snapshot(
    kind: str, *, users: int, trials: int, path: Path | None = None
) -> None:
    if kind not in _ADMIN_GROWTH_SNAPSHOT_KEYS:
        raise ValueError(f"unknown growth snapshot kind: {kind}")
    path = path or _admin_growth_snapshot_path()
    # Merge into raw JSON so a failed/legacy sibling key is not wiped on save.
    raw = _read_raw_admin_growth_snapshots(path)
    for key, row in _load_admin_growth_snapshots(path).items():
        if "users" in row:
            raw[key] = {"users": int(row["users"]), "trials": int(row["trials"])}
    raw[kind] = {"users": int(users), "trials": int(trials)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def _previous_calendar_month_bounds(
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """[start, end) of previous calendar month in SCHEDULE_TZ."""
    now = now or datetime.now(SCHEDULE_TZ)
    first_this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if first_this.month == 1:
        first_prev = first_this.replace(year=first_this.year - 1, month=12)
    else:
        first_prev = first_this.replace(month=first_this.month - 1)
    return first_prev, first_this


def _month_period_label(lang: str, year: int, month: int) -> str:
    names = _MONTH_NAMES_RU if lang == "ru" else _MONTH_NAMES_EN
    return f"{names[month]} {year}"


def _format_growth_report(
    lang: str,
    *,
    template_key: str,
    users: int,
    count: int,
    paid: int,
    trials: list[tuple[int, int]],
    previous: dict[str, int] | None,
    period: str | None = None,
) -> str:
    trial_n = len(trials)
    trial_list = "".join(
        t(
            "weekly_trial_line",
            lang,
            user_id=user_id,
            until=datetime.fromtimestamp(until, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            ),
        )
        for user_id, until in trials
    )
    prev_users = previous.get("users") if previous else None
    prev_trials = previous.get("trials") if previous else None
    kwargs: dict[str, object] = {
        "users": users,
        "users_delta": _delta_suffix(users, prev_users),
        "count": count,
        "paid": paid,
        "trials": trial_n,
        "trial_list": trial_list,
        "trials_delta": _delta_suffix(trial_n, prev_trials),
    }
    if period is not None:
        kwargs["period"] = period
    return t(template_key, lang, **kwargs)


async def _send_growth_report_to_admins(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    template_key: str,
    count: int,
    paid: int,
    trials: list[tuple[int, int]],
    snapshot_kind: str,
    period_for_lang: Callable[[str], str] | None = None,
) -> None:
    from config import ADMIN_USER_IDS

    if not ADMIN_USER_IDS:
        return
    if count <= 0 and paid <= 0:
        return
    db: Database = context.application.bot_data["db"]
    users = db.get_bot_stats().users
    previous = _load_admin_growth_snapshots().get(snapshot_kind)
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        period = period_for_lang(lang) if period_for_lang else None
        text = _format_growth_report(
            lang,
            template_key=template_key,
            users=users,
            count=count,
            paid=paid,
            trials=trials,
            previous=previous,
            period=period,
        )
        await _send_dm_html(
            context.bot,
            db,
            admin_id,
            text,
            outbound_kind=f"growth_{snapshot_kind}",
        )
    _save_admin_growth_snapshot(
        snapshot_kind, users=users, trials=len(trials)
    )


async def daily_bot_stats_snapshot(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    stats = db.get_bot_stats()
    try:
        import max_bot

        stats.max_channel_subscribers = await asyncio.to_thread(
            max_bot.fetch_official_channel_subscribers
        )
    except Exception:
        logger.exception("Max channel subscribers for daily_bot_stats failed")
        stats.max_channel_subscribers = None
    analytics.capture_bot_stats(stats)


def _format_premium_purchase_line(lang: str, row) -> str:
    kind_key = f"premium_kind_{row.kind}"
    kind_label = t(kind_key, lang)
    # Missing keys fall back to dest_invite_link_not_supported in t() — treat
    # that (or an unchanged key) as "no label" and show the raw kind id.
    if kind_label == kind_key or "t.me/+" in kind_label:
        kind_label = row.kind
    if row.kind == "feat" and row.features:
        kind_label = f"{kind_label}: {row.features}"
    elif row.kind == "channel" and row.features:
        kind_label = f"{kind_label}: {row.features}"
    if row.until_unix > 0:
        until = datetime.fromtimestamp(row.until_unix, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    elif str(row.kind or "").startswith("gift_"):
        # Gift purchase rows keep until_unix=0 until redeem; do not say lifetime.
        until = t("premium_until_on_redeem", lang)
    else:
        until = t("premium_until_lifetime", lang)
    source = row.source or "—"
    if row.source_feature:
        source = f"{source}/{row.source_feature}"
    renewal = t(
        "premium_purchase_renewal" if row.is_renewal else "premium_purchase_new",
        lang,
    )
    return t(
        "daily_premium_purchase_line",
        lang,
        user_id=row.user_id,
        renewal=renewal,
        kind=kind_label,
        stars=row.stars,
        until=until,
        source=source,
    )


async def daily_premium_purchases_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM admins a list of new Stars Premium purchases since the last digest."""
    from config import ADMIN_USER_IDS

    if not ADMIN_USER_IDS:
        return
    db: Database = context.application.bot_data["db"]
    rows = db.list_undigested_premium_purchases()
    if not rows:
        return
    renew_count = sum(1 for row in rows if row.is_renewal)
    new_count = len(rows) - renew_count
    delivered = 0
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        lines = "".join(_format_premium_purchase_line(lang, row) for row in rows)
        full_text = t(
            "daily_premium_purchases",
            lang,
            count=len(rows),
            new_count=new_count,
            renew_count=renew_count,
            lines=lines,
        )
        try:
            await context.bot.send_message(admin_id, full_text)
            delivered += 1
        except (BadRequest, Forbidden) as exc:
            logger.warning(
                "Cannot send premium digest to admin %s: %s", admin_id, exc
            )
    if delivered:
        db.mark_premium_purchases_digested([row.id for row in rows])
        return
    logger.error(
        "Premium digest undelivered to all admins; leaving %s purchase(s) undigested",
        len(rows),
    )
    analytics.capture_exception(
        RuntimeError("premium digest undelivered to all admins"),
        properties={"ops": "daily_premium_purchases_report", "purchases": len(rows)},
    )


async def weekly_new_users_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    since = datetime.now(timezone.utc) - timedelta(days=7)
    count = db.count_new_users_since(since)
    paid = db.count_stars_payers_since(since)
    trials = db.list_active_trial_users()
    await _send_growth_report_to_admins(
        context,
        template_key="weekly_new_users",
        count=count,
        paid=paid,
        trials=trials,
        snapshot_kind="weekly",
    )


async def monthly_new_users_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    """1st of month 10:00 MSK — growth stats for the previous calendar month."""
    db: Database = context.application.bot_data["db"]
    start, end = _previous_calendar_month_bounds()
    count = db.count_new_users_between(start, end)
    paid = db.count_stars_payers_between(start, end)
    trials = db.list_active_trial_users()
    await _send_growth_report_to_admins(
        context,
        template_key="monthly_new_users",
        count=count,
        paid=paid,
        trials=trials,
        snapshot_kind="monthly",
        period_for_lang=lambda lang: _month_period_label(lang, start.year, start.month),
    )


async def notify_admins_lucky_premium(
    bot,
    db: Database,
    *,
    user_id: int,
    reason_key: str,
    reason_kwargs: dict,
    until_unix: int,
) -> None:
    from config import ADMIN_USER_IDS
    import premium_lucky as lucky

    if not ADMIN_USER_IDS:
        return
    until = lucky.fmt_until(until_unix)
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        reason = t(reason_key, lang, **reason_kwargs)
        try:
            await bot.send_message(
                admin_id,
                t(
                    "lucky_premium_admin",
                    lang,
                    user_id=user_id,
                    reason=reason,
                    until=until,
                ),
                parse_mode=ParseMode.HTML,
            )
        except (BadRequest, Forbidden) as exc:
            logger.warning(
                "Cannot send lucky Premium notice to admin %s: %s", admin_id, exc
            )


async def grant_and_announce_lucky_nth(
    bot,
    db: Database,
    *,
    user_id: int,
    lang: str,
    user_count: int,
) -> bool:
    """Grant every-Nth free Premium and notify the user + admins. Returns True if granted."""
    import premium_lucky as lucky
    from premium import is_free_chat_member

    # Skip grandfathered (permanent) and FREE_CHAT_ID / «404» members.
    if lucky.is_grandfathered(db, user_id) or await is_free_chat_member(bot, user_id):
        return False
    until = lucky.grant_lucky_month(
        db, user_id, charge_id=lucky.nth_charge_id(user_count)
    )
    if until is None:
        return False
    try:
        await bot.send_message(
            user_id,
            t("lucky_premium_nth", lang, until=lucky.fmt_until(until)),
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning("Cannot send lucky nth Premium to %s: %s", user_id, exc)
    await notify_admins_lucky_premium(
        bot,
        db,
        user_id=user_id,
        reason_key="lucky_premium_reason_nth",
        reason_kwargs={"n": lucky.LUCKY_NTH_EVERY},
        until_unix=until,
    )
    return True


async def monthly_lucky_premium(context: ContextTypes.DEFAULT_TYPE) -> None:
    """1st of month — free Premium for one random user without active paid Premium."""
    from config import ENABLE_PREMIUM
    import premium_lucky as lucky

    if not ENABLE_PREMIUM:
        return
    db: Database = context.application.bot_data["db"]
    user_id = await lucky.pick_monthly_lucky_user(context.bot, db)
    if user_id is None:
        logger.info("Monthly lucky Premium: no eligible user")
        return
    until = lucky.grant_lucky_month(
        db, user_id, charge_id=lucky.monthly_charge_id()
    )
    if until is None:
        return
    lang = db.get_user_locale(user_id) or DEFAULT_LOCALE
    try:
        await context.bot.send_message(
            user_id,
            t("lucky_premium_monthly", lang, until=lucky.fmt_until(until)),
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning("Cannot send monthly lucky Premium to %s: %s", user_id, exc)
    month = datetime.now(SCHEDULE_TZ).strftime("%Y-%m")
    await notify_admins_lucky_premium(
        context.bot,
        db,
        user_id=user_id,
        reason_key="lucky_premium_reason_monthly",
        reason_kwargs={"month": month},
        until_unix=until,
    )


# Same issue can fire created + reopened (or webhook retries) within minutes —
# collapse to one admin DM per fingerprint/name for this window.
_POSTHOG_ISSUE_NOTIFY_COOLDOWN_SEC = 45 * 60
_POSTHOG_ISSUE_NOTIFY_MAX_KEYS = 200


def _posthog_issue_notify_cooldown_path() -> Path:
    from config import DATABASE_PATH

    return (
        Path(DATABASE_PATH).expanduser().resolve().parent
        / "posthog_issue_notify_cooldown.json"
    )


def _posthog_issue_notify_key(payload: dict[str, str]) -> str:
    fingerprint = (payload.get("fingerprint") or "").strip()
    if fingerprint:
        return f"fp:{fingerprint}"
    name = (payload.get("name") or "").strip().lower()
    if name:
        return f"name:{name}"
    return f"kind:{(payload.get('kind') or 'created').strip()}"


def _load_posthog_issue_notify_times(path: Path) -> dict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for key, ts in raw.items():
        try:
            out[str(key)] = float(ts)
        except (TypeError, ValueError):
            continue
    return out


def _save_posthog_issue_notify_times(path: Path, times: dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep freshest keys only.
    kept = sorted(times.items(), key=lambda item: item[1])[-_POSTHOG_ISSUE_NOTIFY_MAX_KEYS:]
    path.write_text(
        json.dumps({k: v for k, v in kept}, ensure_ascii=False),
        encoding="utf-8",
    )


def should_notify_posthog_issue(
    payload: dict[str, str],
    *,
    now: float | None = None,
    path: Path | None = None,
    cooldown_sec: int = _POSTHOG_ISSUE_NOTIFY_COOLDOWN_SEC,
) -> bool:
    """False when this issue key was already notified within cooldown_sec."""
    key = _posthog_issue_notify_key(payload)
    if not key:
        return True
    path = path or _posthog_issue_notify_cooldown_path()
    now = time.time() if now is None else now
    times = _load_posthog_issue_notify_times(path)
    last = times.get(key)
    if last is not None and (now - last) < cooldown_sec:
        return False
    return True


def mark_posthog_issue_notified(
    payload: dict[str, str],
    *,
    now: float | None = None,
    path: Path | None = None,
) -> None:
    key = _posthog_issue_notify_key(payload)
    if not key:
        return
    path = path or _posthog_issue_notify_cooldown_path()
    now = time.time() if now is None else now
    times = _load_posthog_issue_notify_times(path)
    times[key] = now
    try:
        _save_posthog_issue_notify_times(path, times)
    except OSError:
        logger.warning("Could not persist PostHog issue notify cooldown", exc_info=True)


_ADMIN_DESCRIPTION_MAX = 1200


def _admin_issue_description(description: str, *, label: str) -> str:
    """Brief translated Telegram-HTML description for one admin alert.

    The raw markdown is cut before conversion, and the translated HTML is cut
    only at a complete tag boundary, because Telegram rejects a message that
    has a start tag without its end tag.
    """
    from translate import (
        markdown_to_telegram_html,
        translate_text,
        truncate_telegram_html,
    )

    text = description.strip()
    if not text:
        return ""
    if len(text) > _ADMIN_DESCRIPTION_MAX:
        text = text[: _ADMIN_DESCRIPTION_MAX - 1] + "…"
    desc_html = markdown_to_telegram_html(text)
    try:
        desc_ru = translate_text(desc_html, target_lang="ru")
    except Exception:
        logger.exception("DeepL description translate failed for %s", label)
        desc_ru = desc_html
    return truncate_telegram_html(desc_ru, _ADMIN_DESCRIPTION_MAX)


def _telegram_rejects_html(exc: BaseException) -> bool:
    """Telegram refused the message body because its HTML entities do not parse."""
    return isinstance(exc, BadRequest) and "parse entities" in str(exc).lower()


async def _send_admin_alert(
    bot: Any,
    admin_id: int,
    text: str,
    *,
    label: str,
    reply_markup: Any = None,
) -> bool:
    """Send one admin alert; send again as plain text when Telegram refuses the markup.

    A refused HTML body loses the whole alert, so the same content goes out once
    more without parse_mode. Returns True when the admin got the message.
    """
    from translate import telegram_html_to_plain

    kwargs: dict[str, Any] = {"disable_web_page_preview": True}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    try:
        await bot.send_message(admin_id, text, parse_mode=ParseMode.HTML, **kwargs)
        return True
    except BadRequest as exc:
        if not _telegram_rejects_html(exc):
            logger.warning("Cannot send %s to admin %s: %s", label, admin_id, exc)
            return False
        logger.warning(
            "Telegram rejected %s markup for admin %s: %s; resending as plain text",
            label,
            admin_id,
            exc,
        )
    except Forbidden as exc:
        logger.warning("Cannot send %s to admin %s: %s", label, admin_id, exc)
        return False
    except (NetworkError, RetryAfter) as exc:
        # Keep looping: one transient DM must not cancel the rest.
        logger.warning(
            "Transient Telegram error sending %s to admin %s: %s", label, admin_id, exc
        )
        return False
    try:
        await bot.send_message(admin_id, telegram_html_to_plain(text), **kwargs)
        return True
    except (BadRequest, Forbidden, NetworkError, RetryAfter) as exc:
        logger.warning(
            "Plain-text resend of %s to admin %s failed: %s", label, admin_id, exc
        )
        return False


async def notify_admins_max_comment(
    application: Application, payload: dict[str, str]
) -> bool:
    """Telegram DM to ADMIN_USER_IDS when someone comments on the official Max channel."""
    from config import ADMIN_USER_IDS

    if not ADMIN_USER_IDS:
        return True
    db: Database = application.bot_data["db"]
    text_raw = (payload.get("text") or "").strip()
    if not text_raw:
        return True
    username = (payload.get("username") or "").strip()
    name = (payload.get("name") or "").strip()
    user_id = (payload.get("user_id") or "").strip()
    if username:
        author = f"@{html.escape(username)}"
    elif name:
        author = html.escape(name)
    elif user_id:
        author = f"<code>{html.escape(user_id)}</code>"
    else:
        author = "—"
    channel = html.escape((payload.get("channel_url") or "https://max.ru/channel_twitchbot").strip())
    post_id = (payload.get("post_id") or "").strip()
    post_block = (
        f"\n\nPost: <code>{html.escape(post_id)}</code>" if post_id else ""
    )
    delivered = False
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        text = t(
            "max_comment_body",
            lang,
            title=t("max_comment_title", lang),
            channel=channel,
            author=author,
            text=html.escape(text_raw),
            post=post_block,
        )
        if await _send_admin_alert(
            application.bot, admin_id, text, label="Max comment"
        ):
            delivered = True
    return delivered


async def notify_admins_posthog_issue(
    application: Application, payload: dict[str, str]
) -> bool:
    """Telegram DM to ADMIN_USER_IDS for PostHog Issue created/reopened/spiking.

    Returns True when no retry is needed (delivered, cooldown hit, or no admins).
    """
    from config import ADMIN_USER_IDS
    from translate import translate_text

    if not ADMIN_USER_IDS:
        return True
    if not should_notify_posthog_issue(payload):
        logger.info(
            "Skipping duplicate PostHog admin notify key=%s kind=%s",
            _posthog_issue_notify_key(payload),
            payload.get("kind"),
        )
        return True
    db: Database = application.bot_data["db"]
    kind = payload.get("kind") or "created"
    name = (payload.get("name") or "Issue").strip()
    description = (payload.get("description") or "").strip()
    url = (payload.get("url") or "").strip()
    # Brief Russian summary for admins (DeepL when available).
    try:
        name_ru = translate_text(name, target_lang="ru")
    except Exception:
        logger.exception("DeepL name translate failed for PostHog issue")
        name_ru = name
    desc_ru = _admin_issue_description(description, label="PostHog issue")
    if kind == "spiking":
        bucket = (payload.get("current_bucket_value") or "").strip()
        baseline = (payload.get("computed_baseline") or "").strip()
        if bucket or baseline:
            spike_line = f"{bucket or '—'} / baseline {baseline or '—'}"
            desc_ru = (desc_ru + "\n" if desc_ru else "") + html.escape(spike_line)
    link_block = f"\n\n{html.escape(url)}" if url else ""
    desc_block = desc_ru + "\n" if desc_ru else ""
    delivered = False
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        if kind == "report":
            title_key = "posthog_report_created"
        elif kind == "reopened":
            title_key = "posthog_issue_reopened"
        elif kind == "spiking":
            title_key = "posthog_issue_spiking"
        else:
            title_key = "posthog_issue_created"
        text = t(
            "posthog_issue_body",
            lang,
            title=t(title_key, lang),
            name=html.escape(name_ru),
            description=desc_block,
            link=link_block,
        )
        if await _send_admin_alert(
            application.bot, admin_id, text, label="PostHog issue"
        ):
            delivered = True
    if delivered:
        mark_posthog_issue_notified(payload)
    return delivered


async def notify_admins_hostkey_login(
    application: Application, payload: dict[str, str]
) -> bool:
    """Telegram DM to ADMIN_USER_IDS when Hostkey InvAPI API key is used."""
    from config import ADMIN_USER_IDS

    if not ADMIN_USER_IDS:
        return True
    db: Database = application.bot_data["db"]
    ip = html.escape((payload.get("ip") or "—").strip() or "—")
    email = html.escape((payload.get("email") or "—").strip() or "—")
    success = html.escape((payload.get("success") or "—").strip() or "—")
    when = html.escape((payload.get("time") or "—").strip() or "—")
    key_name = html.escape((payload.get("key_name") or "—").strip() or "—")
    detail_raw = (payload.get("detail") or "").strip()
    detail_block = f"\n{html.escape(detail_raw)}" if detail_raw else ""
    delivered = False
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        text = t(
            "hostkey_login_body",
            lang,
            title=t("hostkey_login_title", lang),
            ip=ip,
            email=email,
            success=success,
            time=when,
            key_name=key_name,
            detail=detail_block,
        )
        if await _send_admin_alert(
            application.bot,
            admin_id,
            text,
            label="Hostkey API login",
            reply_markup=dm_main_menu_keyboard(lang),
        ):
            delivered = True
    return delivered


_POSTHOG_SEEN_REPORTS_MAX = 200


def _is_unchanged_message_edit(exc: BaseException) -> bool:
    return isinstance(exc, BadRequest) and "not modified" in str(exc).lower()


def _is_stale_callback_query(exc: BaseException) -> bool:
    """Telegram: answerCallbackQuery after ~30s or invalid/expired query id."""
    if not isinstance(exc, BadRequest):
        return False
    msg = str(exc).lower()
    return "query is too old" in msg or "query id is invalid" in msg


def _posthog_seen_reports_path() -> Path:
    from config import DATABASE_PATH

    return Path(DATABASE_PATH).expanduser().resolve().parent / "posthog_seen_reports.json"


def _load_posthog_seen_report_ids(path: Path) -> set[str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return set()
    if isinstance(raw, list):
        return {str(x) for x in raw if x}
    if isinstance(raw, dict) and isinstance(raw.get("ids"), list):
        return {str(x) for x in raw["ids"] if x}
    return set()


def _save_posthog_seen_report_ids(path: Path, ids: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = sorted(ids)[-_POSTHOG_SEEN_REPORTS_MAX:]
    path.write_text(json.dumps(kept), encoding="utf-8")


def _is_http_timeout(exc: BaseException) -> bool:
    """True for socket/urlopen timeouts (incl. URLError wrapping TimeoutError)."""
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(getattr(exc, "reason", None), TimeoutError)


def _is_transient_network_error(exc: BaseException) -> bool:
    """True for timeouts and connection-level failures (DNS, unreachable, reset)."""
    import ssl
    import urllib.error

    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        return isinstance(reason, OSError) and not isinstance(reason, ssl.SSLError)
    return isinstance(exc, (TimeoutError, ConnectionError))


async def poll_posthog_inbox_reports(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll PostHog Inbox reports API and notify admins about new ones."""
    from config import POSTHOG_PERSONAL_API_KEY, POSTHOG_PROJECT_ID

    if not POSTHOG_PERSONAL_API_KEY:
        if not context.application.bot_data.get("_posthog_poll_key_warned"):
            context.application.bot_data["_posthog_poll_key_warned"] = True
            logger.error(
                "PostHog Inbox reports poll skipped: POSTHOG_API_KEY_PERSONAL unset"
            )
        return

    host = "https://us.posthog.com"
    url = f"{host}/api/projects/{POSTHOG_PROJECT_ID}/signals/reports/?limit=10"

    import urllib.request

    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {POSTHOG_PERSONAL_API_KEY}"}
    )
    try:
        raw = await asyncio.to_thread(
            lambda: urllib.request.urlopen(req, timeout=30).read()
        )
        data = json.loads(raw)
    except Exception as exc:
        # Transient API slowness or network blip: next 5m poll recovers; avoid ERROR→Scout noise.
        if _is_transient_network_error(exc):
            logger.warning("PostHog Inbox reports poll network error: %s", exc)
            return
        logger.exception("PostHog Inbox reports poll failed")
        return

    reports = data.get("results") or []
    if not reports:
        return

    path = _posthog_seen_reports_path()
    seen: set[str] = context.application.bot_data.setdefault(
        "_posthog_seen_reports", set()
    )
    seen.update(_load_posthog_seen_report_ids(path))
    seeded = path.is_file()

    for report in reports:
        rid = str(report.get("id") or "")
        if not rid or rid in seen:
            continue
        if not seeded:
            seen.add(rid)
            continue
        title = (report.get("title") or "").strip()
        if not title:
            continue
        summary = (report.get("summary") or "").strip()
        status = report.get("status") or ""
        pr_url = report.get("implementation_pr_url") or ""
        report_url = (
            f"{host}/project/{POSTHOG_PROJECT_ID}/inbox/reports/{rid}"
        )
        payload = {
            "kind": "report",
            "name": title,
            "description": summary,
            "url": pr_url or report_url,
            "fingerprint": rid,
            "status": status,
        }
        # Record seen only after delivery (or cooldown), so a failed send retries.
        if await notify_admins_posthog_issue(context.application, payload):
            seen.add(rid)

    try:
        _save_posthog_seen_report_ids(path, seen)
    except OSError:
        logger.warning("Could not persist PostHog seen reports", exc_info=True)


_POLYLANE_SEEN_ISSUES_MAX = 200
_POLYLANE_ISSUE_LIMIT = 20


def _polylane_seen_issues_path() -> Path:
    from config import DATABASE_PATH

    return Path(DATABASE_PATH).expanduser().resolve().parent / "polylane_seen_issues.json"


def _load_polylane_seen_issue_ids(path: Path) -> set[str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return set()
    if isinstance(raw, list):
        return {str(x) for x in raw if x}
    if isinstance(raw, dict) and isinstance(raw.get("ids"), list):
        return {str(x) for x in raw["ids"] if x}
    return set()


def _save_polylane_seen_issue_ids(path: Path, ids: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = sorted(ids)[-_POLYLANE_SEEN_ISSUES_MAX:]
    path.write_text(json.dumps(kept), encoding="utf-8")


def _polylane_api_get(path: str, *, api_key: str, host: str) -> dict[str, Any]:
    import urllib.request

    url = f"{host}{path}"
    req = urllib.request.Request(
        url,
        headers={
            "x-api-key": api_key,
            "User-Agent": "twitch-telegram-bot",
            "Accept": "application/json",
        },
    )
    raw = urllib.request.urlopen(req, timeout=30).read()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("polylane response is not an object")
    return data


def _resolve_polylane_workspace_id(
    application: Application, *, api_key: str, host: str
) -> str | None:
    from config import POLYLANE_WORKSPACE_ID

    cached = application.bot_data.get("_polylane_workspace_id")
    if isinstance(cached, str) and cached:
        return cached
    if POLYLANE_WORKSPACE_ID:
        application.bot_data["_polylane_workspace_id"] = POLYLANE_WORKSPACE_ID
        return POLYLANE_WORKSPACE_ID
    data = _polylane_api_get("/v1/workspaces", api_key=api_key, host=host)
    items = ((data.get("result") or {}).get("items")) or []
    if not items:
        return None
    wid = str(items[0].get("id") or "").strip()
    if not wid:
        return None
    application.bot_data["_polylane_workspace_id"] = wid
    return wid


async def notify_admins_polylane_issue(
    application: Application, payload: dict[str, str]
) -> bool:
    """Telegram DM to ADMIN_USER_IDS for a new Polylane issue.

    Returns True when at least one admin got the alert (or there are no admins).
    """
    from config import ADMIN_USER_IDS
    from translate import translate_text

    if not ADMIN_USER_IDS:
        return True
    db: Database = application.bot_data["db"]
    name = (payload.get("name") or "Issue").strip()
    description = (payload.get("description") or "").strip()
    url = (payload.get("url") or "").strip()
    severity = (payload.get("severity") or "").strip()
    try:
        name_ru = translate_text(name, target_lang="ru")
    except Exception:
        logger.exception("DeepL name translate failed for Polylane issue")
        name_ru = name
    desc_ru = _admin_issue_description(description, label="Polylane issue")
    sev_block = f"{html.escape(severity)} · " if severity else ""
    link_block = f"\n\n{html.escape(url)}" if url else ""
    desc_block = desc_ru + "\n" if desc_ru else ""
    delivered = False
    for admin_id in ADMIN_USER_IDS:
        lang = db.get_user_locale(admin_id) or DEFAULT_LOCALE
        text = t(
            "polylane_issue_body",
            lang,
            title=t("polylane_issue_created", lang),
            severity=sev_block,
            name=html.escape(name_ru),
            description=desc_block,
            link=link_block,
        )
        if await _send_admin_alert(
            application.bot,
            admin_id,
            text,
            label="Polylane issue",
            reply_markup=dm_main_menu_keyboard(lang),
        ):
            delivered = True
    return delivered


async def poll_polylane_new_issues(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll Polylane for status=new issues and notify admins about unseen ones."""
    from config import POLYLANE_API_HOST, POLYLANE_API_KEY
    from urllib.parse import quote

    if not POLYLANE_API_KEY:
        if not context.application.bot_data.get("_polylane_poll_key_warned"):
            context.application.bot_data["_polylane_poll_key_warned"] = True
            logger.info("Polylane new-issue poll skipped: POLYLANE_API_KEY unset")
        return

    try:
        workspace_id = await asyncio.to_thread(
            _resolve_polylane_workspace_id,
            context.application,
            api_key=POLYLANE_API_KEY,
            host=POLYLANE_API_HOST,
        )
    except Exception as exc:
        if _is_transient_network_error(exc):
            logger.warning("Polylane workspace resolve network error: %s", exc)
            return
        logger.exception("Polylane workspace resolve failed")
        return
    if not workspace_id:
        logger.warning("Polylane new-issue poll: no workspace for API key")
        return

    path_q = (
        f"/v1/issues/{quote(workspace_id, safe='')}"
        f"?status=new&limit={_POLYLANE_ISSUE_LIMIT}&excludeDuplicates=true"
    )
    try:
        data = await asyncio.to_thread(
            _polylane_api_get,
            path_q,
            api_key=POLYLANE_API_KEY,
            host=POLYLANE_API_HOST,
        )
    except Exception as exc:
        if _is_transient_network_error(exc):
            logger.warning("Polylane new-issue poll network error: %s", exc)
            return
        logger.exception("Polylane new-issue poll failed")
        return

    issues = ((data.get("result") or {}).get("items")) or []
    path = _polylane_seen_issues_path()
    seen: set[str] = context.application.bot_data.setdefault(
        "_polylane_seen_issues", set()
    )
    seen.update(_load_polylane_seen_issue_ids(path))
    seeded = path.is_file()

    for issue in issues:
        if not isinstance(issue, dict):
            continue
        iid = str(issue.get("id") or "").strip()
        if not iid or iid in seen:
            continue
        if not seeded:
            seen.add(iid)
            continue
        # API already filters status=new; keep a hard gate for safety.
        if str(issue.get("status") or "").strip() != "new":
            continue
        title = (issue.get("title") or "").strip()
        if not title:
            continue
        summary = (
            (issue.get("summary") or issue.get("message") or issue.get("reasoning") or "")
            .strip()
        )
        url = str(issue.get("_html_url") or "").strip()
        if not url:
            url = f"https://console.polylane.com/issues/{iid}"
        payload = {
            "kind": "created",
            "name": title,
            "description": summary,
            "url": url,
            "fingerprint": iid,
            "status": "new",
            "severity": str(issue.get("severity") or "").strip(),
        }
        if await notify_admins_polylane_issue(context.application, payload):
            seen.add(iid)

    try:
        _save_polylane_seen_issue_ids(path, seen)
    except OSError:
        logger.warning("Could not persist Polylane seen issues", exc_info=True)

