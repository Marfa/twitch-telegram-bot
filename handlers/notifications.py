from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, ContextTypes

from bot_helpers import _send_dm_html, _user_notifications_paused
from db import (
    Database,
    Subscription,
    category_filter_allows,
    category_watch_is_digest,
    has_category_filter,
    is_category_watch_sub,
    is_on_notify_cooldown,
    parse_category_watch_prefs,
)
from handlers.alert_history import _vod_offset_seconds
from handlers.delivery import (
    _send_notification,
    unpin_orphaned_alert_pins,
    unpin_stream_alert_messages,
)
from handlers.background_jobs import run_leader_once
from handlers.stream_preview import clear_preview_refresh
from i18n import DEFAULT_LOCALE, format_duration_hm, t
from twitch import (
    TEAM_MEMBERS_CACHE_TTL_SEC,
    TwitchClient,
    accumulate_viewer_stats,
    filter_streams_for_watch,
    is_game_cover_image,
    render_template,
    should_ignore_igdb_categories,
    should_ignore_stream,
    stream_duration_minutes,
    stream_end_snapshot,
)

logger = logging.getLogger(__name__)

_WATCH_CATEGORY_NOTIFY_CAP = 5
# Default digest mute for new game / Drops alerts (editable; 0 = off).
CATEGORY_WATCH_COOLDOWN_MINUTES = 60
CATEGORY_WATCH_COOLDOWN_MINUTES_MAX = 24 * 60
# Helix can omit category right after go-live; wait once, then send with whatever we get.
LIVE_GAME_RECHECK_SECONDS = 20
# game_cover: total waits (incl. first) before sending with fallback placeholder.
LIVE_GAME_RECHECK_COVER_ATTEMPTS = 2
# Helix can return empty title right after go-live; re-poll a few times for {name}.
LIVE_TITLE_RECHECK_ATTEMPTS = 3
# Multistream: if secondary platforms are offline, wait then send anyway.
MULTISTREAM_WAIT_SECONDS = 15 * 60
# External live probes: provider blips (Kick 5xx, resets) only warn; a channel
# still failing after this many polls in a row logs one error.
EXTERNAL_PROBE_ERROR_AFTER = 10
_external_probe_failures: dict[str, int] = {}

ALERT_JOB_LIVE = "live"
ALERT_JOB_END = "end"
ALERT_JOB_CATEGORY = "category"
ALERT_JOB_MULTISTREAM = "multistream"
ALERT_JOB_LIVE_GAME = "live_game"
ALERT_JOB_REPEAT = "repeat"
ALERT_JOB_TRANSPORT = "transport"

# Defer alert sends while Telegram circuit is open / after transport TimedOut.
TRANSPORT_RETRY_DELAY_SEC = 45
TRANSPORT_RETRY_MAX_ATTEMPTS = 20


def transport_job_name(sub_id: int, alert_type: str, stream_id: str) -> str:
    sid = (stream_id or "").strip() or "none"
    at = (alert_type or "live").strip() or "live"
    return f"transport_{int(sub_id)}_{at}_{sid}"


def _jsonable_stream_snapshot(stream: dict | None) -> dict:
    if not stream:
        return {}
    out: dict = {}
    for key, value in stream.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[str(key)] = value
    return out


def enqueue_transport_alert_retry(
    db: Database,
    job_queue,
    *,
    sub_id: int,
    alert_type: str,
    stream_id: str = "",
    stream: dict | None = None,
    vod_offset_seconds: int | None = None,
    transport_attempt: int = 1,
) -> str:
    """Persist one deferred alert send per (sub, type, stream). Returns job name."""
    name = transport_job_name(sub_id, alert_type, stream_id)
    payload: dict = {
        "sub_id": int(sub_id),
        "alert_type": (alert_type or "live").strip() or "live",
        "stream_id": (stream_id or "").strip(),
        "transport_attempt": max(1, int(transport_attempt)),
        "silent_offline": True,
    }
    snap = _jsonable_stream_snapshot(stream)
    if snap:
        payload["stream_snapshot"] = snap
    if vod_offset_seconds is not None:
        payload["vod_offset_seconds"] = int(vod_offset_seconds)
    if job_queue is None:
        due = datetime.now(timezone.utc) + timedelta(seconds=TRANSPORT_RETRY_DELAY_SEC)
        db.upsert_pending_alert_job(
            name,
            kind=ALERT_JOB_TRANSPORT,
            sub_id=int(sub_id),
            due_at=due.isoformat(),
            payload=payload,
        )
        return name
    schedule_alert_run_once(
        job_queue,
        _send_transport_retry_notification,
        when=float(TRANSPORT_RETRY_DELAY_SEC),
        data=payload,
        name=name,
        replace_existing=True,
        db=db,
        kind=ALERT_JOB_TRANSPORT,
    )
    return name


def flush_transport_retries(application: Application) -> int:
    """Re-arm due transport jobs to run soon after the circuit closes."""
    db: Database | None = application.bot_data.get("db")
    jq = application.job_queue
    if db is None or jq is None:
        return 0
    application.bot_data["job_queue"] = jq
    flushed = 0
    for row in db.list_pending_alert_jobs():
        if row.kind != ALERT_JOB_TRANSPORT:
            continue
        payload = dict(row.payload or {})
        payload.setdefault("sub_id", row.sub_id)
        schedule_alert_run_once(
            jq,
            _send_transport_retry_notification,
            when=1.0,
            data=payload,
            name=row.job_name,
            replace_existing=True,
            db=db,
            kind=ALERT_JOB_TRANSPORT,
        )
        flushed += 1
    if flushed:
        logger.info("Flushed %s deferred Telegram transport alert(s)", flushed)
    return flushed


async def probe_telegram_circuit(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic getMe while the circuit is open; flush deferred alerts on recovery."""
    import telegram_circuit

    if not telegram_circuit.is_open():
        return
    if await telegram_circuit.probe_get_me(context.bot, force=True):
        flush_transport_retries(context.application)


async def _send_transport_retry_notification(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Deliver a deferred alert once Telegram looks reachable again."""
    import stream_platforms as sp
    import telegram_circuit
    from bot import _render_sub_template

    job_data = dict(context.job.data or {})
    sub_id = int(job_data.get("sub_id") or 0)
    alert_type = str(job_data.get("alert_type") or "live")
    stream_id = str(job_data.get("stream_id") or "")
    attempt = max(1, int(job_data.get("transport_attempt") or 1))
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    jq = context.application.job_queue

    if telegram_circuit.is_open():
        await telegram_circuit.probe_get_me(context.bot, force=True)
    if telegram_circuit.is_open():
        if attempt >= TRANSPORT_RETRY_MAX_ATTEMPTS:
            _consume_pending_alert_job(context)
            logger.warning(
                "Dropping transport retry after %s attempts sub=%s type=%s stream=%s",
                attempt,
                sub_id,
                alert_type,
                stream_id,
            )
            return
        job_data["transport_attempt"] = attempt + 1
        schedule_alert_run_once(
            jq,
            _send_transport_retry_notification,
            when=float(TRANSPORT_RETRY_DELAY_SEC),
            data=job_data,
            name=transport_job_name(sub_id, alert_type, stream_id),
            replace_existing=True,
            db=db,
            kind=ALERT_JOB_TRANSPORT,
        )
        return

    _consume_pending_alert_job(context)
    sub = db.get_subscription_by_id(sub_id)
    if not sub or not sub.enabled:
        return
    sub = _sub_for_delivery(db, sub)
    bot_data = context.application.bot_data
    external = sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=sub.twitch_user_id,
    )
    # External channels alert on go-live only (the wizard clears end/category),
    # and Helix cannot resolve their ext: ids, so other types have nothing to send.
    if external and alert_type != "live":
        return

    if alert_type == "end":
        if not sub.notify_on_end:
            return
        try:
            live_streams = await asyncio.to_thread(
                twitch.get_live_streams, [sub.twitch_user_id]
            )
        except Exception:
            logger.exception(
                "Twitch poll failed for transport end retry sub %s", sub_id
            )
            if attempt < TRANSPORT_RETRY_MAX_ATTEMPTS:
                enqueue_transport_alert_retry(
                    db,
                    jq,
                    sub_id=sub_id,
                    alert_type=alert_type,
                    stream_id=stream_id,
                    stream=job_data.get("stream_snapshot")
                    if isinstance(job_data.get("stream_snapshot"), dict)
                    else None,
                    transport_attempt=attempt + 1,
                )
            return
        if sub.twitch_user_id in live_streams:
            return
        if is_on_notify_cooldown(sub):
            return
        end_stream = _end_stream_from_job(job_data)
        lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
        username, game, title, extra = _end_alert_template_args(sub, end_stream, lang)
        text = _render_sub_template(
            sub,
            username,
            game,
            title,
            twitch=twitch,
            stream=end_stream,
            extra=extra,
        )
        text = _with_top_donations_suffix(db, sub, text, end_stream)
        await _send_notification(
            context.bot,
            db,
            sub,
            text,
            alert_type="end",
            stream=end_stream,
            stream_id=stream_id,
            twitch=twitch,
            bot_data=bot_data,
            job_queue=jq,
        )
        return

    if alert_type == "category":
        if not _wants_category_change_alert(sub):
            return
        try:
            live_streams = await asyncio.to_thread(
                twitch.get_live_streams, [sub.twitch_user_id]
            )
        except Exception:
            logger.exception(
                "Twitch poll failed for transport category retry sub %s", sub_id
            )
            if attempt < TRANSPORT_RETRY_MAX_ATTEMPTS:
                enqueue_transport_alert_retry(
                    db,
                    jq,
                    sub_id=sub_id,
                    alert_type=alert_type,
                    stream_id=stream_id,
                    vod_offset_seconds=job_data.get("vod_offset_seconds"),
                    transport_attempt=attempt + 1,
                )
            return
        if sub.twitch_user_id not in live_streams:
            return
        if is_on_notify_cooldown(sub):
            return
        stream = live_streams[sub.twitch_user_id]
        username = stream.get("user_login", stream.get("user_name", ""))
        game = stream.get("game_name", "")
        title = stream.get("title", "")
        if await _should_skip_ignored_alert(
            sub, db, twitch, game, title, stream.get("game_id")
        ):
            return
        if _should_skip_category_filter(sub, stream.get("game_id")):
            return
        text = _render_sub_template(
            sub, username, game, title, twitch=twitch, stream=stream
        )
        vod_off = job_data.get("vod_offset_seconds")
        await _send_notification(
            context.bot,
            db,
            sub,
            text,
            alert_type="category",
            stream=stream,
            stream_id=stream_id or str(stream.get("id") or ""),
            vod_offset_seconds=int(vod_off) if vod_off is not None else _vod_offset_seconds(stream),
            twitch=twitch,
            bot_data=bot_data,
            job_queue=jq,
        )
        return

    # Default: live (and category-watch digests that used alert_type=live).
    if not sub.notify_on_live and not is_category_watch_sub(sub):
        return
    if external:
        state, stream = await asyncio.to_thread(_probe_external_stream, sub)
        if state == "error":
            if attempt < TRANSPORT_RETRY_MAX_ATTEMPTS:
                enqueue_transport_alert_retry(
                    db,
                    jq,
                    sub_id=sub_id,
                    alert_type="live",
                    stream_id=stream_id,
                    transport_attempt=attempt + 1,
                )
            return
        if state != "live":
            return
        if is_on_notify_cooldown(sub):
            return
        username = str(stream.get("user_login") or "")
        game = str(stream.get("game_name") or "")
        title = str(stream.get("title") or "")
        twitch = context.application.bot_data.get("twitch")
        if await _should_skip_ignored_alert(
            sub, db, twitch, game, title, stream.get("game_id")
        ):
            return
        text = _render_sub_template(
            sub,
            username,
            game,
            title,
            twitch=twitch,
            stream=stream,
        )
        await _send_notification(
            context.bot,
            db,
            sub,
            text,
            alert_type="live",
            stream=stream,
            stream_id=stream_id,
            twitch=twitch,
            bot_data=bot_data,
            job_queue=jq,
        )
        return
    try:
        live_streams = await asyncio.to_thread(
            twitch.get_live_streams, [sub.twitch_user_id]
        )
    except Exception:
        logger.exception(
            "Twitch poll failed for transport live retry sub %s", sub_id
        )
        if attempt < TRANSPORT_RETRY_MAX_ATTEMPTS:
            enqueue_transport_alert_retry(
                db,
                jq,
                sub_id=sub_id,
                alert_type="live",
                stream_id=stream_id,
                transport_attempt=attempt + 1,
            )
        return
    if sub.twitch_user_id not in live_streams:
        return
    if is_on_notify_cooldown(sub):
        return
    stream = live_streams[sub.twitch_user_id]
    username = stream.get("user_login", stream.get("user_name", ""))
    game = stream.get("game_name", "")
    title = stream.get("title", "")
    if await _should_skip_ignored_alert(
        sub, db, twitch, game, title, stream.get("game_id")
    ):
        return
    if _should_skip_category_filter(sub, stream.get("game_id")):
        return
    text = _render_sub_template(
        sub, username, game, title, twitch=twitch, stream=stream
    )
    await _send_notification(
        context.bot,
        db,
        sub,
        text,
        alert_type="live",
        stream=stream,
        stream_id=stream_id or str(stream.get("id") or ""),
        twitch=twitch,
        bot_data=bot_data,
        job_queue=jq,
    )


def _sub_for_delivery(db: Database, sub: Subscription) -> Subscription:
    """Advanced options cleared when unentitled (schedule + send paths)."""
    import premium as prem

    return prem.subscription_for_delivery(db, sub)


async def _should_skip_ignored_alert(
    sub: Subscription,
    db: Database,
    twitch: TwitchClient,
    game: str,
    title: str,
    game_id: str | int | None,
) -> bool:
    """Keyword + IGDB ignore when entitled; no Premium/beta → send (fail-closed entitlement)."""
    import beta as beta_features
    import premium as prem
    from bot import _effective_ignore_keywords
    from twitch import IGNORE_IGDB_BETA_ID

    # After beta ends, grants_premium_feature stops → without Premium ignore does nothing.
    if not prem.has_feature_sync(db, sub.owner_id, "ignore_keywords"):
        return False
    if should_ignore_stream(_effective_ignore_keywords(sub, db), game, title):
        return True
    if not sub.use_global_ignore:
        return False
    if not beta_features.is_enabled(db, sub.owner_id, IGNORE_IGDB_BETA_ID):
        return False
    stored = db.get_global_ignore_igdb(sub.owner_id)
    if not stored:
        return False
    gid = str(game_id or "").strip()
    if not gid:
        return False
    try:
        meta = await asyncio.to_thread(
            twitch.igdb_game_meta_for_twitch_category, gid
        )
    except Exception:
        logger.warning(
            "IGDB ignore check failed for game_id=%s; sending alert", gid, exc_info=True
        )
        return False
    if meta is None:
        return False
    return should_ignore_igdb_categories(meta, stored)


def _should_skip_category_filter(sub: Subscription, game_id: str | int | None) -> bool:
    """True when allowlist is set and Helix game_id is not in it."""
    return not category_filter_allows(sub, game_id)


def _wants_category_change_alert(sub: Subscription) -> bool:
    """Category-change type, or live sub with a category allowlist (mid-stream match)."""
    if sub.notify_on_category_change:
        return True
    return bool(sub.notify_on_live) and has_category_filter(sub)


def category_watch_cooldown_minutes(sub: Subscription) -> int:
    """Per-sub mute in minutes. 0 = no cooldown (explicit)."""
    return max(0, int(getattr(sub, "suppress_repeat_minutes", 0) or 0))


def _category_watch_cooling_down(sub: Subscription) -> bool:
    if category_watch_cooldown_minutes(sub) <= 0:
        return False
    from db.models import _parse_utc

    until = _parse_utc(getattr(sub, "notify_cooldown_until", None))
    if until is None:
        return False
    return datetime.now(timezone.utc) < until


def apply_category_watch_cooldown(db: Database, sub: Subscription) -> None:
    minutes = category_watch_cooldown_minutes(sub)
    if minutes > 0:
        db.set_notify_cooldown(sub.id, minutes)
    else:
        clear = getattr(db, "clear_notify_cooldown", None)
        if callable(clear):
            clear(sub.id)


async def _multistream_gate_ok(sub) -> bool:
    """True if no multistream list, or all listed platforms are live."""
    import multistream as ms

    channels = ms.parse_multistream_channels(
        getattr(sub, "multistream_channels", None)
    )
    if not channels:
        return True
    return await asyncio.to_thread(ms.all_channels_online, channels)


def schedule_alert_run_once(
    job_queue,
    callback,
    *,
    when: float,
    data: dict | None,
    name: str,
    replace_existing: bool = False,
    db: Database | None = None,
    kind: str | None = None,
    persist: bool = True,
) -> None:
    """Schedule a one-shot alert job that survives stalls and process restarts.

    Default APScheduler misfire grace is ~1s, so a busy poll tick can emit
    EVENT_JOB_MISSED and drop the delayed live/end/category send. Grace at
    least the delay window keeps a late tick delivering instead of skipping.
    Stable ``id`` (= name) also makes misfire logs identifiable.

    When ``db`` + ``kind`` are set, the job is persisted so a container
    recreate can restore it in ``restore_pending_alert_jobs``. Restores pass
    ``persist=False`` so they cannot recreate a row another container claimed.
    """
    if job_queue is None:
        return
    delay = max(0.0, float(when))
    grace = max(120, int(delay) + 60)
    payload = dict(data or {})
    if db is not None and kind and persist:
        due = datetime.now(timezone.utc) + timedelta(seconds=delay)
        db.upsert_pending_alert_job(
            name,
            kind=kind,
            sub_id=int(payload.get("sub_id") or 0),
            due_at=due.isoformat(),
            payload=payload,
        )
    async def _claim_callback(context: ContextTypes.DEFAULT_TYPE) -> None:
        # One container can delete the persisted row. An idle color leaves it.
        if db is not None and kind and not db.delete_pending_alert_job(name):
            return
        await callback(context)

    run_leader_once(
        job_queue,
        _claim_callback,
        when=delay,
        data=payload,
        name=name,
        job_kwargs={
            "id": name,
            "replace_existing": replace_existing,
            "misfire_grace_time": grace,
            "coalesce": True,
        },
    )


def _consume_pending_alert_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database | None = context.application.bot_data.get("db")
    if db is None or context.job is None:
        return
    name = getattr(context.job, "name", None) or getattr(context.job, "id", None)
    if name:
        db.delete_pending_alert_job(str(name))


def _schedule_multistream_wait(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    sub_id: int,
    stream_id: str,
) -> None:
    """Defer live send until MULTISTREAM_WAIT_SECONDS, then force-send if still live."""
    name = f"multistream_{sub_id}"
    jq = context.job_queue
    db: Database = context.application.bot_data["db"]
    if jq is None:
        return
    try:
        for job in jq.get_jobs_by_name(name):
            job.schedule_removal()
    except Exception:
        pass
    db.delete_pending_alert_job(name)
    schedule_alert_run_once(
        jq,
        _send_delayed_notification,
        when=MULTISTREAM_WAIT_SECONDS,
        data={
            "sub_id": sub_id,
            "stream_id": stream_id,
            "silent_offline": True,
            "multistream_force": True,
        },
        name=name,
        replace_existing=True,
        db=db,
        kind=ALERT_JOB_MULTISTREAM,
    )
    logger.info(
        "Multistream wait %ss for sub=%s — will send even if platforms stay offline",
        MULTISTREAM_WAIT_SECONDS,
        sub_id,
    )


def delayed_live_job_name(sub_id: int) -> str:
    return f"delay_{int(sub_id)}"


def delayed_end_job_name(sub_id: int) -> str:
    return f"delay_end_{int(sub_id)}"


def has_pending_named_jobs(job_queue, name: str, *, db: Database | None = None) -> bool:
    if job_queue is not None:
        try:
            if job_queue.get_jobs_by_name(name):
                return True
        except Exception:
            pass
    if db is not None and db.has_pending_alert_job(name):
        return True
    return False


def schedule_delayed_live_notification(
    job_queue,
    *,
    sub_id: int,
    stream_id: str,
    delay_minutes: int,
    db: Database | None = None,
    extra_data: dict | None = None,
) -> bool:
    """Arm one delayed live send for the first edge; ignore later stream_id changes until it fires."""
    if job_queue is None or int(delay_minutes or 0) <= 0:
        return False
    name = delayed_live_job_name(sub_id)
    if has_pending_named_jobs(job_queue, name, db=db):
        return False
    data: dict = {"sub_id": sub_id, "stream_id": stream_id}
    if extra_data:
        data.update(extra_data)
    schedule_alert_run_once(
        job_queue,
        _send_delayed_notification,
        when=int(delay_minutes) * 60,
        data=data,
        name=name,
        db=db,
        kind=ALERT_JOB_LIVE,
    )
    return True


def schedule_repeat_interval_job(
    job_queue,
    *,
    db: Database,
    sub_id: int,
    stream_id: str,
    minutes: int,
) -> None:
    """Arm one interval tick ``minutes`` from now (survives restart via pending jobs)."""
    from alert_repeats import repeat_notify_job_name

    mins = int(minutes or 0)
    if job_queue is None or mins <= 0:
        return
    name = repeat_notify_job_name(int(sub_id), mins)
    schedule_alert_run_once(
        job_queue,
        _send_repeat_notification,
        when=mins * 60,
        data={
            "sub_id": int(sub_id),
            "stream_id": str(stream_id or "").strip(),
            "minutes": mins,
        },
        name=name,
        replace_existing=True,
        db=db,
        kind=ALERT_JOB_REPEAT,
    )


def schedule_repeat_notify_jobs(
    job_queue,
    *,
    db: Database,
    sub: Subscription,
    stream_id: str,
) -> None:
    """Arm CSV-minute interval ticks after a successful live alert (then re-arm each tick)."""
    from alert_repeats import (
        format_repeat_notify_minutes,
        parse_repeat_notify_minutes,
    )

    if job_queue is None:
        return
    minutes_list = parse_repeat_notify_minutes(
        getattr(sub, "repeat_notify_minutes", "")
    )
    if not minutes_list:
        return
    # Normalize stored blob once (empty string stays empty).
    _ = format_repeat_notify_minutes(minutes_list)
    sid = str(stream_id or "").strip()
    for minutes in minutes_list:
        schedule_repeat_interval_job(
            job_queue,
            db=db,
            sub_id=sub.id,
            stream_id=sid,
            minutes=minutes,
        )


def cancel_repeat_notify_jobs(
    job_queue,
    db: Database | None,
    sub_id: int,
) -> None:
    from alert_repeats import repeat_notify_job_prefix

    prefix = repeat_notify_job_prefix(sub_id)
    if job_queue is not None:
        try:
            for job in list(job_queue.jobs()):
                name = getattr(job, "name", None) or getattr(job, "id", None)
                if name and str(name).startswith(prefix):
                    job.schedule_removal()
        except Exception:
            logger.exception("Failed removing repeat jobs for sub %s", sub_id)
    if db is None:
        return
    for row in db.list_pending_alert_jobs():
        if str(row.job_name).startswith(prefix):
            db.delete_pending_alert_job(row.job_name)


def restore_pending_alert_jobs(application: Application) -> int:
    """Re-arm delayed alert jobs after process restart. Returns restored count."""
    db: Database | None = application.bot_data.get("db")
    jq = application.job_queue
    if db is None or jq is None:
        return 0
    application.bot_data["job_queue"] = jq
    kind_cb = {
        ALERT_JOB_LIVE: _send_delayed_notification,
        ALERT_JOB_END: _send_delayed_end_notification,
        ALERT_JOB_CATEGORY: _send_delayed_category_notification,
        ALERT_JOB_MULTISTREAM: _send_delayed_notification,
        ALERT_JOB_LIVE_GAME: _send_delayed_notification,
        ALERT_JOB_REPEAT: _send_repeat_notification,
        ALERT_JOB_TRANSPORT: _send_transport_retry_notification,
    }
    now = datetime.now(timezone.utc)
    restored = 0
    for row in db.list_pending_alert_jobs():
        callback = kind_cb.get(row.kind)
        if callback is None:
            logger.warning("Dropping unknown pending alert job kind=%s", row.kind)
            db.delete_pending_alert_job(row.job_name)
            continue
        try:
            due = datetime.fromisoformat(row.due_at.replace("Z", "+00:00"))
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
        except ValueError:
            due = now
        when = max(0.0, (due - now).total_seconds())
        # Already in queue (e.g. double restore) — keep DB row, skip re-add.
        if has_pending_named_jobs(jq, row.job_name):
            continue
        payload = dict(row.payload or {})
        payload.setdefault("sub_id", row.sub_id)
        schedule_alert_run_once(
            jq,
            callback,
            when=when,
            data=payload,
            name=row.job_name,
            replace_existing=True,
            db=db,
            kind=row.kind,
            persist=False,
        )
        restored += 1
    if restored:
        logger.info("Restored %s pending alert delay job(s)", restored)
    return restored


def _probe_external_stream(sub: Subscription) -> tuple[str, dict]:
    """Probe an external channel, telling a probe failure from an ended stream.

    Returns ``("live", stream)``, ``("offline", {})`` or ``("error", {})``, so a
    caller that retries keeps the alert when only the probe failed.
    """
    import stream_platforms as sp

    ch = sp.channel_from_subscription(
        stream_platform=getattr(sub, "stream_platform", "") or "",
        twitch_username=sub.twitch_username,
        twitch_user_id=sub.twitch_user_id,
        stream_url=getattr(sub, "stream_url", "") or "",
    )
    if ch is None:
        return "offline", {}
    try:
        online, stream_url = sp.external_live_state(ch)
    except Exception as exc:
        import multistream as ms

        if not isinstance(exc, ms.TikTokRateLimited):
            logger.exception(
                "External live probe failed sub=%s platform=%s",
                sub.id,
                getattr(ch, "platform", ""),
            )
        return "error", {}
    if not online:
        return "offline", {}
    login = (ch.label or ch.channel_id or sub.twitch_username or "").strip()
    stream = {
        "id": sub.twitch_user_id,
        "user_login": login,
        "user_name": login,
        "title": "",
        "game_name": "",
        "url": stream_url,
        "started_at": "",
    }
    stream = sp.enrich_external_live_stream(ch, stream)
    return "live", stream


def _external_stream_snapshot(sub: Subscription) -> dict | None:
    """Return a minimal live stream dict for an external sub, or None if offline."""
    state, stream = _probe_external_stream(sub)
    return stream if state == "live" else None


async def _send_delayed_notification(context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot import _render_sub_template
    import stream_platforms as sp

    _consume_pending_alert_job(context)
    job_data = context.job.data or {}
    sub_id = job_data["sub_id"]
    silent_offline = bool(job_data.get("silent_offline"))
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    sub = db.get_subscription_by_id(sub_id)
    if not sub or not sub.enabled or not sub.notify_on_live:
        return
    sub = _sub_for_delivery(db, sub)

    external = sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=sub.twitch_user_id,
    )
    is_team = sp.is_twitch_team_subscription(
        stream_platform=getattr(sub, "stream_platform", None)
    )
    poll_uid = str(job_data.get("member_user_id") or "").strip() or sub.twitch_user_id
    stream: dict | None = None
    if external:
        stream = await asyncio.to_thread(_external_stream_snapshot, sub)
        live_streams = {sub.twitch_user_id: stream} if stream else {}
        poll_uid = sub.twitch_user_id
    else:
        try:
            live_streams = await asyncio.to_thread(
                twitch.get_live_streams, [poll_uid]
            )
        except Exception:
            logger.exception(
                "Twitch poll failed for delayed notification sub %s", sub_id
            )
            return

    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    if poll_uid not in live_streams or not live_streams.get(poll_uid):
        if silent_offline:
            return
        if _user_notifications_paused(db, sub.owner_id):
            return
        preview = render_template(
            sub.message_template,
            sub.twitch_username,
            "—",
            "—",
            extra={"url": str(getattr(sub, "stream_url", "") or "")}
            if external
            else None,
        )
        try:
            await context.bot.send_message(
                sub.owner_id,
                t("delayed_not_sent", lang, message=preview),
            )
        except (BadRequest, Forbidden) as exc:
            logger.warning("Cannot notify owner %s: %s", sub.owner_id, exc)
        return

    stream = live_streams[poll_uid]
    if is_on_notify_cooldown(sub):
        return
    username = stream.get("user_login", stream.get("user_name", ""))
    game = stream.get("game_name", "")
    title = stream.get("title", "")
    # game_cover: Helix often still has empty category after the first wait — retry once.
    # {name}: empty title right after go-live gets a few more re-polls.
    if bool(job_data.get("live_game_recheck")):
        attempt = int(job_data.get("live_game_attempt") or 1)
        game_pending = needs_live_game_recheck(game, 0) and is_game_cover_image(
            sub.image_file_id
        )
        title_pending = not external and _live_title_pending(
            sub, title, str(job_data.get("stream_id") or "")
        )
        cap = (
            LIVE_TITLE_RECHECK_ATTEMPTS
            if title_pending
            else LIVE_GAME_RECHECK_COVER_ATTEMPTS
        )
        if (game_pending or title_pending) and attempt < cap:
            retry_data = {
                "sub_id": sub.id,
                "silent_offline": True,
                "stream_id": str(job_data.get("stream_id") or ""),
                "live_game_recheck": True,
                "live_game_attempt": attempt + 1,
            }
            if job_data.get("member_user_id"):
                retry_data["member_user_id"] = job_data.get("member_user_id")
            if job_data.get("team_name") or job_data.get("team_member"):
                retry_data["team_name"] = job_data.get("team_name") or ""
                retry_data["team_member"] = job_data.get("team_member") or ""
            schedule_alert_run_once(
                context.job_queue,
                _send_delayed_notification,
                when=LIVE_GAME_RECHECK_SECONDS,
                data=retry_data,
                name=f"live_game_{sub.id}",
                replace_existing=True,
                db=db,
                kind=ALERT_JOB_LIVE_GAME,
            )
            return
    if await _should_skip_ignored_alert(
        sub, db, twitch, game, title, stream.get("game_id")
    ):
        return
    if _should_skip_category_filter(sub, stream.get("game_id")):
        return
    force_ms = bool(job_data.get("multistream_force"))
    if not force_ms and not await _multistream_gate_ok(sub):
        _schedule_multistream_wait(
            context, sub_id=sub_id, stream_id=str(job_data.get("stream_id") or "")
        )
        return
    team_extra = None
    if is_team or job_data.get("team_name") or job_data.get("team_member"):
        team_extra = {
            "team_name": str(job_data.get("team_name") or sub.twitch_username or "—"),
            "team_member": str(
                job_data.get("team_member") or username or "—"
            ),
        }
    text = _render_sub_template(
        sub,
        username,
        game,
        title,
        twitch=twitch,
        stream=stream,
        extra=team_extra,
    )
    await _send_notification(
        context.bot,
        db,
        sub,
        text,
        alert_type="live",
        stream=stream,
        stream_id=str(job_data.get("stream_id") or ""),
        twitch=twitch,
        bot_data=context.application.bot_data,
        job_queue=context.application.job_queue,
    )


async def _send_repeat_notification(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Re-send the same live alert on each interval tick; skip if offline / when-last.

    Each configured minute value is an independent interval: after a tick (send or
    skip-while-still-live) the same interval is re-armed until the stream goes offline.
    """
    from alert_repeats import is_last_alert_in_chat
    from bot import _render_sub_template

    _consume_pending_alert_job(context)
    job_data = context.job.data or {}
    sub_id = int(job_data.get("sub_id") or 0)
    minutes = int(job_data.get("minutes") or 0)
    stream_id = str(job_data.get("stream_id") or "")
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    jq = context.application.job_queue

    def _rearm(*, sid: str | None = None) -> None:
        schedule_repeat_interval_job(
            jq,
            db=db,
            sub_id=sub_id,
            stream_id=sid if sid is not None else stream_id,
            minutes=minutes,
        )

    sub = db.get_subscription_by_id(sub_id)
    if not sub or not sub.enabled or not sub.notify_on_live:
        return
    sub = _sub_for_delivery(db, sub)
    from alert_repeats import parse_repeat_notify_minutes

    # Entitlement lost: drop this interval (do not re-arm).
    if minutes not in parse_repeat_notify_minutes(
        getattr(sub, "repeat_notify_minutes", "")
    ):
        return
    import stream_platforms as sp

    external = sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=sub.twitch_user_id,
    )
    if external:
        state, stream = await asyncio.to_thread(_probe_external_stream, sub)
        if state == "error":
            _rearm()
            return
        live_streams = {sub.twitch_user_id: stream} if state == "live" else {}
    else:
        try:
            live_streams = await asyncio.to_thread(
                twitch.get_live_streams, [sub.twitch_user_id]
            )
        except Exception:
            logger.exception("Twitch poll failed for repeat notification sub %s", sub_id)
            # Keep the interval cadence across a transient Helix blip.
            _rearm()
            return
    if sub.twitch_user_id not in live_streams:
        return
    try:
        if bool(getattr(sub, "block_repeat_when_last", False)) and is_last_alert_in_chat(
            db, sub
        ):
            logger.info(
                "Skip repeat sub=%s: block_repeat_when_last and alert is still last",
                sub.id,
            )
            return
        stream = live_streams[sub.twitch_user_id]
        username = stream.get("user_login", stream.get("user_name", ""))
        game = stream.get("game_name", "")
        title = stream.get("title", "")
        if await _should_skip_ignored_alert(
            sub, db, twitch, game, title, stream.get("game_id")
        ):
            return
        if _should_skip_category_filter(sub, stream.get("game_id")):
            return
        sid = stream_id or str(stream.get("id") or "")
        text = _render_sub_template(
            sub, username, game, title, twitch=twitch, stream=stream
        )
        await _send_notification(
            context.bot,
            db,
            sub,
            text,
            alert_type="live",
            stream=stream,
            stream_id=sid,
            twitch=twitch,
            bot_data=context.application.bot_data,
            job_queue=jq,
            is_scheduled_repeat=True,
        )
        stream_id = sid
    finally:
        # Still live: re-arm this interval (send, when-last skip, or filter skip).
        _rearm(sid=stream_id)


async def _send_delayed_end_notification(context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot import _render_sub_template

    _consume_pending_alert_job(context)
    job_data = context.job.data or {}
    sub_id = job_data["sub_id"]
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    sub = db.get_subscription_by_id(sub_id)
    if not sub or not sub.enabled or not sub.notify_on_end:
        return
    sub = _sub_for_delivery(db, sub)
    poll_uid = str(job_data.get("member_user_id") or "").strip() or sub.twitch_user_id

    try:
        live_streams = await asyncio.to_thread(
            twitch.get_live_streams, [poll_uid]
        )
    except Exception:
        logger.exception("Twitch poll failed for delayed end notification sub %s", sub_id)
        return

    if poll_uid in live_streams:
        return
    if is_on_notify_cooldown(sub):
        return
    end_stream = _end_stream_from_job(job_data)
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    username, game, title, extra = _end_alert_template_args(sub, end_stream, lang)
    if job_data.get("team_name") or job_data.get("team_member"):
        extra = {
            **(extra or {}),
            "team_name": str(job_data.get("team_name") or sub.twitch_username or "—"),
            "team_member": str(
                job_data.get("team_member")
                or (end_stream or {}).get("user_login")
                or username
                or "—"
            ),
        }
        if not username:
            username = str(job_data.get("team_member") or sub.twitch_username)
    text = _render_sub_template(
        sub,
        username,
        game,
        title,
        twitch=twitch,
        stream=end_stream,
        extra=extra,
    )
    text = _with_top_donations_suffix(db, sub, text, end_stream)
    await _send_notification(
        context.bot,
        db,
        sub,
        text,
        alert_type="end",
        stream=end_stream,
        stream_id=str(job_data.get("stream_id") or ""),
        twitch=twitch,
        bot_data=context.application.bot_data,
    )


async def _send_delayed_category_notification(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    from bot import _render_sub_template

    _consume_pending_alert_job(context)
    sub_id = context.job.data["sub_id"]
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    sub = db.get_subscription_by_id(sub_id)
    if not sub or not sub.enabled:
        return
    sub = _sub_for_delivery(db, sub)
    if not _wants_category_change_alert(sub):
        return
    job_data = context.job.data or {}
    poll_uid = str(job_data.get("member_user_id") or "").strip() or sub.twitch_user_id

    try:
        live_streams = await asyncio.to_thread(
            twitch.get_live_streams, [poll_uid]
        )
    except Exception:
        logger.exception(
            "Twitch poll failed for delayed category notification sub %s", sub_id
        )
        return

    if poll_uid not in live_streams:
        return
    if is_on_notify_cooldown(sub):
        return
    stream = live_streams[poll_uid]
    username = stream.get("user_login", stream.get("user_name", ""))
    game = stream.get("game_name", "")
    title = stream.get("title", "")
    if await _should_skip_ignored_alert(
        sub, db, twitch, game, title, stream.get("game_id")
    ):
        return
    if _should_skip_category_filter(sub, stream.get("game_id")):
        return
    team_extra = None
    if job_data.get("team_name") or job_data.get("team_member"):
        team_extra = {
            "team_name": str(job_data.get("team_name") or sub.twitch_username or "—"),
            "team_member": str(job_data.get("team_member") or username or "—"),
        }
    text = _render_sub_template(
        sub,
        username,
        game,
        title,
        twitch=twitch,
        stream=stream,
        extra=team_extra,
    )
    await _send_notification(
        context.bot,
        db,
        sub,
        text,
        alert_type="category",
        stream=stream,
        stream_id=str(job_data.get("stream_id") or ""),
        vod_offset_seconds=job_data.get("vod_offset_seconds"),
        twitch=twitch,
        bot_data=context.application.bot_data,
    )


async def _notify_premium_expiries(
    context: ContextTypes.DEFAULT_TYPE, db: Database
) -> None:
    """Send Premium trial-expiry, pay-reminder and Stars-grace DMs for one tick.

    Each DM is that recipient's own outcome (``_send_dm_html``), so a blocked or
    failed send leaves the rest of the loop, and the rest of the tick, running.
    """
    import premium as prem
    from bot_helpers import _user_lang
    from config import CHECK_INTERVAL

    expired_trials = await asyncio.to_thread(prem.expire_due_trials, db)
    if expired_trials:
        logger.info("Expired %s premium trial(s)", len(expired_trials))
        max_age = max(int(CHECK_INTERVAL) * 2, 120)
        now = int(datetime.now(timezone.utc).timestamp())
        for user_id, trial_until in expired_trials:
            if not prem.trial_expiry_should_notify(
                trial_until, now=now, max_age_sec=max_age
            ):
                continue
            if db.is_bot_blocked(user_id):
                continue
            # Same-day exclusivity with demo / pay-abandon / unfinished-wizard nudges.
            if not db.try_claim_engagement_nudge_day(user_id):
                continue
            lang = _user_lang(context, user_id) or DEFAULT_LOCALE
            from i18n import premium_trial_winback_keyboard
            from premium_handlers import _period_alert_count
            import analytics as _analytics

            alerts = _period_alert_count(db, user_id)
            show_month = prem.user_has_delivered_alert(db, user_id)
            _analytics.capture(
                user_id,
                "premium_trial_winback_shown",
                {"alerts": alerts},
            )
            await _send_dm_html(
                context.bot,
                db,
                user_id,
                t("premium_trial_expired_winback", lang, alerts=alerts),
                reply_markup=premium_trial_winback_keyboard(
                    lang, show_month=show_month
                ),
                outbound_kind="trial_expiry",
            )

    from premium_handlers import send_pay_reminder_dm, send_stars_grace_dm

    pay_reminders = await asyncio.to_thread(prem.claim_pay_reminders, db)
    if pay_reminders:
        logger.info("Premium pay reminder(s): %s", len(pay_reminders))
        for reminder in pay_reminders:
            if db.is_bot_blocked(reminder.user_id):
                continue
            lang = _user_lang(context, reminder.user_id) or DEFAULT_LOCALE
            await send_pay_reminder_dm(context.bot, db, reminder, lang)

    stars_grace_new = await asyncio.to_thread(prem.process_stars_expiry_grace, db)
    if stars_grace_new:
        logger.info("Stars Premium grace started for %s user(s)", len(stars_grace_new))
        for user_id in stars_grace_new:
            if db.is_bot_blocked(user_id):
                continue
            lang = _user_lang(context, user_id) or DEFAULT_LOCALE
            await send_stars_grace_dm(context.bot, db, user_id, lang)

    claim_abandon = getattr(db, "claim_premium_pay_abandon_reminders", None)
    abandon: list[tuple[int, str]] = []
    if callable(claim_abandon):
        abandon = await asyncio.to_thread(
            claim_abandon,
            now_unix=int(datetime.now(timezone.utc).timestamp()),
            after_seconds=int(prem.PAY_ABANDON_REMIND_SECONDS),
        )
    if abandon:
        import analytics as _analytics
        from i18n import dm_main_menu_keyboard
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        logger.info("Premium pay abandon reminder(s): %s", len(abandon))
        for user_id, kind in abandon:
            if db.is_bot_blocked(user_id):
                continue
            st = prem.get_status(db, user_id)
            if st.has_full_plan or st.trial_active:
                continue
            if not prem.user_has_delivered_alert(db, user_id):
                continue
            # Same-day exclusivity with demo / trial / unfinished-wizard nudges.
            # Abandon already claimed above → skip is permanent for this start.
            if not db.try_claim_engagement_nudge_day(user_id):
                continue
            lang = _user_lang(context, user_id) or DEFAULT_LOCALE
            _analytics.capture(
                user_id,
                "premium_pay_abandon_reminded",
                {"kind": kind},
            )
            rows = [
                [
                    InlineKeyboardButton(
                        t("btn_premium_features", lang),
                        callback_data="premium:features",
                    )
                ]
            ]
            rows.extend(dm_main_menu_keyboard(lang).inline_keyboard)
            await _send_dm_html(
                context.bot,
                db,
                user_id,
                t("premium_pay_abandon_remind", lang),
                reply_markup=InlineKeyboardMarkup(rows),
                outbound_kind="premium_pay_abandon",
            )


def _team_extra(meta: dict, member_login: str) -> dict[str, str]:
    display = str(meta.get("display_name") or meta.get("team_name") or "").strip()
    member = (member_login or "").strip()
    return {
        "team_name": display or "—",
        "team_member": member or "—",
    }


def _resolve_team_meta(
    twitch: TwitchClient,
    bot_data: dict,
    team_name: str,
) -> dict | None:
    """Cached Helix team → {team_name, display_name, user_ids, login_by_uid}."""
    slug = (team_name or "").strip().lower()
    if not slug:
        return None
    cache: dict = bot_data.setdefault("twitch_team_cache", {})
    now = datetime.now(timezone.utc).timestamp()
    hit = cache.get(slug)
    if (
        isinstance(hit, dict)
        and now - float(hit.get("fetched_at") or 0) < TEAM_MEMBERS_CACHE_TTL_SEC
    ):
        return hit
    try:
        team = twitch.get_team(slug)
    except Exception:
        logger.exception("Twitch team refresh failed for %s", slug)
        return hit if isinstance(hit, dict) else None
    if not team:
        cache.pop(slug, None)
        return None
    login_by_uid: dict[str, str] = {}
    for user in team.get("users") or []:
        uid = str(user.get("user_id") or "").strip()
        login = str(user.get("user_login") or "").strip().lower()
        if uid and login:
            login_by_uid[uid] = login
    meta = {
        "team_name": str(team.get("team_name") or slug).strip().lower() or slug,
        "display_name": str(
            team.get("team_display_name") or team.get("team_name") or slug
        ).strip()
        or slug,
        "user_ids": set(login_by_uid),
        "login_by_uid": login_by_uid,
        "fetched_at": now,
    }
    cache[slug] = meta
    return meta


def _build_team_member_index(
    twitch: TwitchClient,
    bot_data: dict,
    team_subs: list[Subscription],
) -> tuple[dict[str, list[tuple[Subscription, dict]]], set[str]]:
    """member_uid → [(sub, meta), …] and the set of all member Helix ids."""
    index: dict[str, list[tuple[Subscription, dict]]] = {}
    member_ids: set[str] = set()
    for sub in team_subs:
        meta = _resolve_team_meta(twitch, bot_data, sub.twitch_username)
        if not meta:
            continue
        for uid in meta["user_ids"]:
            index.setdefault(uid, []).append((sub, meta))
            member_ids.add(uid)
    return index, member_ids


async def check_streams(context: ContextTypes.DEFAULT_TYPE) -> None:
    import time as _time

    import premium as prem
    from bot import _render_sub_template
    from config import CHECK_INTERVAL

    started = _time.monotonic()
    phase_started = started
    phases: list[tuple[str, float]] = []

    def _phase(name: str) -> None:
        nonlocal phase_started
        now = _time.monotonic()
        phases.append((name, now - phase_started))
        phase_started = now

    def _log_duration() -> None:
        elapsed = _time.monotonic() - started
        phase_s = " ".join(f"{name}={sec:.1f}s" for name, sec in phases)
        # WARN when a tick approaches/exceeds the schedule so PostHog logs catch backlog.
        if elapsed >= float(CHECK_INTERVAL):
            logger.warning(
                "check_streams took %.1fs (interval=%ss) phases: %s",
                elapsed,
                CHECK_INTERVAL,
                phase_s or "(none)",
            )
        elif elapsed >= float(CHECK_INTERVAL) * 0.5:
            logger.info(
                "check_streams took %.1fs (interval=%ss) phases: %s",
                elapsed,
                CHECK_INTERVAL,
                phase_s or "(none)",
            )

    db: Database = context.application.bot_data["db"]
    import telegram_circuit

    if telegram_circuit.is_open():
        if await telegram_circuit.probe_get_me(context.bot):
            flush_transport_retries(context.application)

    await _notify_premium_expiries(context, db)

    lost_labels = await prem.revoke_stale_premium_labels(context.bot, db)
    if lost_labels:
        logger.info("Premium label revoked for %s user(s)", len(lost_labels))
        from bot_helpers import _user_lang
        from i18n import dm_main_menu_keyboard

        for uid in lost_labels:
            if db.is_bot_blocked(uid):
                continue
            lang = _user_lang(context, uid) or DEFAULT_LOCALE
            await _send_dm_html(
                context.bot,
                db,
                uid,
                t("premium_label_lost", lang),
                reply_markup=dm_main_menu_keyboard(lang),
                outbound_kind="premium_label_lost",
            )

    paused_unentitled = await prem.expire_unentitled_alerts(context.bot, db)
    if paused_unentitled:
        logger.info(
            "Paused %s alert(s) after Premium/feature expiry", paused_unentitled
        )
    _phase("premium")

    twitch: TwitchClient = context.application.bot_data["twitch"]
    last_live: dict[str, bool] = context.application.bot_data.setdefault("last_live", {})
    last_games: dict[str, str] = context.application.bot_data.setdefault("last_games", {})
    last_game_names: dict[str, str] = context.application.bot_data.setdefault(
        "last_game_names", {}
    )
    last_stream_ids: dict[str, str] = context.application.bot_data.setdefault(
        "last_stream_ids", {}
    )
    last_streams: dict[str, dict] = context.application.bot_data.setdefault(
        "last_streams", {}
    )
    # Seed-only when no DB snapshot yet; restored snapshot sets primed=True so
    # downtime transitions still fire without re-alerting already-live channels.
    primed = bool(context.application.bot_data.get("last_live_primed"))

    user_ids = db.get_unique_twitch_user_ids()
    category_watch_subs = db.get_enabled_category_watch_subscriptions()
    external_subs = db.get_enabled_external_live_subscriptions()
    team_subs = db.get_enabled_team_subscriptions()
    team_member_index: dict[str, list[tuple[Subscription, dict]]] = {}
    if team_subs:
        team_member_index, team_member_ids = await asyncio.to_thread(
            _build_team_member_index,
            twitch,
            context.application.bot_data,
            team_subs,
        )
        if team_member_ids:
            user_ids = list(dict.fromkeys([*user_ids, *sorted(team_member_ids)]))
    if (
        not user_ids
        and not category_watch_subs
        and not external_subs
        and not team_subs
    ):
        from health import note_check_streams_ok

        note_check_streams_ok()
        _log_duration()
        return

    live_streams: dict[str, dict] = {}
    helix_ok = True
    if user_ids:
        # Half the interval, so the later phases still fit in the same tick.
        from config import CHECK_INTERVAL

        helix_budget_sec = max(10.0, float(CHECK_INTERVAL) / 2)
        try:
            # Priority consumer of the app-token budget in twitch.py: this poll
            # draws the reserve, so a burst in a user-facing caller cannot make
            # the tick abort and skip the go-live alerts.
            live_streams = await asyncio.to_thread(
                twitch.get_live_streams,
                user_ids,
                budget_sec=helix_budget_sec,
                priority=True,
            )
        except Exception as exc:
            logger.exception("Twitch poll failed")
            import analytics

            analytics.capture_exception(
                exc,
                properties={"ops": "check_streams_helix", "user_ids": len(user_ids)},
            )
            _phase("helix")
            helix_ok = False
        else:
            _phase("helix")
            was_primed = primed
            went_live, went_offline = live_transitions(
                last_live, user_ids, live_streams, primed=primed
            )
            # New Helix stream id while still "live" (missed offline gap / downtime).
            stream_restarts = stream_id_restart_uids(
                primed=primed,
                live_streams=live_streams,
                last_stream_ids=last_stream_ids,
                went_live=went_live,
            )
            # Cold start: no went_offline edges — still drop pins for anyone offline now.
            if not was_primed:
                await unpin_orphaned_alert_pins(
                    context.bot, db, live_user_ids=set(live_streams)
                )
            ended_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            restart_end_streams: dict[str, dict | None] = {}
            restart_old_sids: dict[str, str] = {}
            for uid in stream_restarts:
                restart_old_sids[uid] = last_stream_ids.get(uid, "")
                end_stream = _offline_end_stream(
                    uid,
                    last_streams=last_streams,
                    last_games=last_games,
                    last_game_names=last_game_names,
                )
                if end_stream and end_stream.get("started_at"):
                    end_stream = dict(end_stream)
                    end_stream["ended_at"] = ended_at
                restart_end_streams[uid] = end_stream
            for uid, stream in live_streams.items():
                snap = stream_end_snapshot(stream)
                if snap:
                    last_streams[uid] = accumulate_viewer_stats(
                        last_streams.get(uid) if uid not in stream_restarts else None,
                        snap,
                    )
            # Snapshot before category_change_events clears offline uids from last_*.
            offline_end_streams: dict[str, dict | None] = {}
            for uid in went_offline:
                end_stream = _offline_end_stream(
                    uid,
                    last_streams=last_streams,
                    last_games=last_games,
                    last_game_names=last_game_names,
                )
                if end_stream and end_stream.get("started_at"):
                    end_stream = dict(end_stream)
                    end_stream["ended_at"] = ended_at
                offline_end_streams[uid] = end_stream
            prev_game_names_snapshot = dict(last_game_names)
            category_changed = [
                uid
                for uid in category_change_events(
                    last_games,
                    user_ids,
                    live_streams,
                    primed=primed,
                    last_game_names=last_game_names,
                )
                if uid not in stream_restarts
            ]
            # RGG category-via-game skips these uids until the next RGG poll tick.
            if category_changed:
                from handlers.rgg_live_update import HELIX_CATEGORY_CHANGED_UIDS

                helix_skip = context.application.bot_data.setdefault(
                    HELIX_CATEGORY_CHANGED_UIDS, set()
                )
                helix_skip.update(str(u) for u in category_changed)
            offline_stream_ids = {
                uid: last_stream_ids.get(uid, "") for uid in went_offline
            }
            for uid, stream in live_streams.items():
                sid = str(stream.get("id") or "")
                if sid:
                    last_stream_ids[uid] = sid
            context.application.bot_data["last_live_primed"] = True
            # Persist the category timeline; Proxy VOD builds player
            # chapters from these marks for broadcasts the bot tracked.
            _record_stream_category_marks(
                db,
                went_live=went_live,
                stream_restarts=stream_restarts,
                category_changed=category_changed,
                live_streams=live_streams,
                prev_game_names=prev_game_names_snapshot,
                now_iso=ended_at,
                bot_data=context.application.bot_data,
            )

            # End alerts for stream-id restarts (old broadcast), then live for new id.
            for uid in stream_restarts:
                await unpin_stream_alert_messages(context.bot, db, uid)
                stream_id = restart_old_sids.get(uid, "")
                end_stream = restart_end_streams.get(uid)
                for sub in db.get_enabled_by_twitch_user_id(uid):
                    cancel_repeat_notify_jobs(context.job_queue, db, sub.id)
                    sub = _sub_for_delivery(db, sub)
                    if is_category_watch_sub(sub):
                        continue
                    if not sub.notify_on_end:
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
                    username, game, title, extra = _end_alert_template_args(
                        sub, end_stream, lang
                    )
                    if sub.delay_minutes > 0:
                        delay_data: dict = {
                            "sub_id": sub.id,
                            "stream_id": stream_id,
                        }
                        if end_stream:
                            delay_data["stream_snapshot"] = dict(end_stream)
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_end_notification,
                            when=sub.delay_minutes * 60,
                            data=delay_data,
                            name=delayed_end_job_name(sub.id),
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_END,
                        )
                        continue
                    text = _render_sub_template(
                        sub,
                        username,
                        game,
                        title,
                        twitch=twitch,
                        stream=end_stream,
                        extra=extra,
                    )
                    text = _with_top_donations_suffix(db, sub, text, end_stream)
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="end",
                        stream=end_stream,
                        stream_id=stream_id,
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )

            for uid in list(went_live) + stream_restarts:
                stream = live_streams[uid]
                username = stream.get("user_login", stream.get("user_name", ""))
                game = stream.get("game_name", "")
                title = stream.get("title", "")
                stream_id = str(stream.get("id") or "")
                from handlers.manual_alerts import bind_manual_alert_stream

                for sub in db.get_enabled_by_twitch_user_id(uid):
                    if bool(getattr(sub, "manual_template", False)):
                        bind_manual_alert_stream(db, sub, stream_id)
                for sub in db.get_enabled_by_twitch_user_id(uid):
                    sub = _sub_for_delivery(db, sub)
                    if is_category_watch_sub(sub):
                        continue
                    if not sub.notify_on_live:
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    if await _should_skip_ignored_alert(
                        sub, db, twitch, game, title, stream.get("game_id")
                    ):
                        continue
                    game_id = str(stream.get("game_id") or "").strip()
                    if sub.delay_minutes > 0:
                        # First stream_id arms the delay; further restarts wait until it fires.
                        schedule_delayed_live_notification(
                            context.job_queue,
                            sub_id=sub.id,
                            stream_id=stream_id,
                            delay_minutes=sub.delay_minutes,
                            db=db,
                        )
                        continue
                    # Helix often returns empty game_name for a few seconds after go-live.
                    # With a category allowlist, also wait when game_id is still empty.
                    # Same for title: {name} would render as «—» on a fresh go-live.
                    if (
                        needs_live_game_recheck(game, sub.delay_minutes)
                        or (has_category_filter(sub) and not game_id)
                        or _live_title_pending(sub, title, stream_id)
                    ):
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_notification,
                            when=LIVE_GAME_RECHECK_SECONDS,
                            data={
                                "sub_id": sub.id,
                                "silent_offline": True,
                                "stream_id": stream_id,
                                "live_game_recheck": True,
                                "live_game_attempt": 1,
                            },
                            name=f"live_game_{sub.id}",
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_LIVE_GAME,
                        )
                        continue
                    if _should_skip_category_filter(sub, game_id):
                        continue
                    if not await _multistream_gate_ok(sub):
                        _schedule_multistream_wait(
                            context, sub_id=sub.id, stream_id=stream_id
                        )
                        continue
                    text = _render_sub_template(
                        sub, username, game, title, twitch=twitch, stream=stream
                    )
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="live",
                        stream=stream,
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )

            for uid in list(went_live) + stream_restarts:
                if uid not in team_member_index:
                    continue
                stream = live_streams[uid]
                username = stream.get("user_login", stream.get("user_name", ""))
                game = stream.get("game_name", "")
                title = stream.get("title", "")
                stream_id = str(stream.get("id") or "")
                for sub, meta in team_member_index[uid]:
                    sub = _sub_for_delivery(db, sub)
                    if not sub.notify_on_live:
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    if await _should_skip_ignored_alert(
                        sub, db, twitch, game, title, stream.get("game_id")
                    ):
                        continue
                    game_id = str(stream.get("game_id") or "").strip()
                    team_job = {
                        "member_user_id": uid,
                        "team_name": meta.get("display_name") or "",
                        "team_member": str(username or ""),
                    }
                    if sub.delay_minutes > 0:
                        schedule_delayed_live_notification(
                            context.job_queue,
                            sub_id=sub.id,
                            stream_id=stream_id,
                            delay_minutes=sub.delay_minutes,
                            db=db,
                            extra_data=team_job,
                        )
                        continue
                    if (
                        needs_live_game_recheck(game, sub.delay_minutes)
                        or (has_category_filter(sub) and not game_id)
                        or _live_title_pending(sub, title, stream_id)
                    ):
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_notification,
                            when=LIVE_GAME_RECHECK_SECONDS,
                            data={
                                "sub_id": sub.id,
                                "silent_offline": True,
                                "stream_id": stream_id,
                                "live_game_recheck": True,
                                "live_game_attempt": 1,
                                **team_job,
                            },
                            name=f"live_game_{sub.id}",
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_LIVE_GAME,
                        )
                        continue
                    if _should_skip_category_filter(sub, game_id):
                        continue
                    if not await _multistream_gate_ok(sub):
                        _schedule_multistream_wait(
                            context, sub_id=sub.id, stream_id=stream_id
                        )
                        continue
                    text = _render_sub_template(
                        sub,
                        username,
                        game,
                        title,
                        twitch=twitch,
                        stream=stream,
                        extra=_team_extra(meta, str(username or "")),
                    )
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="live",
                        stream=stream,
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )

            for uid in went_offline:
                await unpin_stream_alert_messages(context.bot, db, uid)
                clear_preview_refresh(
                    context.application.bot_data,
                    [s.id for s in db.get_enabled_by_twitch_user_id(uid)],
                )
                from stream_capture import purge_for_streamer

                purge_for_streamer(uid)
                stream_id = offline_stream_ids.get(uid, "")
                end_stream = offline_end_streams.get(uid)
                for sub in db.get_enabled_by_twitch_user_id(uid):
                    cancel_repeat_notify_jobs(context.job_queue, db, sub.id)
                    sub = _sub_for_delivery(db, sub)
                    if is_category_watch_sub(sub):
                        continue
                    if not sub.notify_on_end:
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
                    username, game, title, extra = _end_alert_template_args(
                        sub, end_stream, lang
                    )
                    if sub.delay_minutes > 0:
                        delay_data = {
                            "sub_id": sub.id,
                            "stream_id": stream_id,
                        }
                        if end_stream:
                            delay_data["stream_snapshot"] = dict(end_stream)
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_end_notification,
                            when=sub.delay_minutes * 60,
                            data=delay_data,
                            name=delayed_end_job_name(sub.id),
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_END,
                        )
                        continue
                    text = _render_sub_template(
                        sub,
                        username,
                        game,
                        title,
                        twitch=twitch,
                        stream=end_stream,
                        extra=extra,
                    )
                    text = _with_top_donations_suffix(db, sub, text, end_stream)
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="end",
                        stream=end_stream,
                        stream_id=stream_id,
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )
                for sub, meta in team_member_index.get(uid, []):
                    cancel_repeat_notify_jobs(context.job_queue, db, sub.id)
                    sub = _sub_for_delivery(db, sub)
                    if not sub.notify_on_end:
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
                    username, game, title, extra = _end_alert_template_args(
                        sub, end_stream, lang
                    )
                    member_login = str(
                        (end_stream or {}).get("user_login")
                        or username
                        or meta.get("login_by_uid", {}).get(uid)
                        or ""
                    )
                    extra = {**(extra or {}), **_team_extra(meta, member_login)}
                    if not username:
                        username = member_login or sub.twitch_username
                    if sub.delay_minutes > 0:
                        delay_data = {
                            "sub_id": sub.id,
                            "stream_id": stream_id,
                            "member_user_id": uid,
                            "team_name": meta.get("display_name") or "",
                            "team_member": member_login,
                        }
                        if end_stream:
                            delay_data["stream_snapshot"] = dict(end_stream)
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_end_notification,
                            when=sub.delay_minutes * 60,
                            data=delay_data,
                            name=delayed_end_job_name(sub.id),
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_END,
                        )
                        continue
                    text = _render_sub_template(
                        sub,
                        username,
                        game,
                        title,
                        twitch=twitch,
                        stream=end_stream,
                        extra=extra,
                    )
                    text = _with_top_donations_suffix(db, sub, text, end_stream)
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="end",
                        stream=end_stream,
                        stream_id=stream_id,
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )
            for uid in went_offline:
                last_streams.pop(uid, None)

            for uid in category_changed:
                stream = live_streams[uid]
                username = stream.get("user_login", stream.get("user_name", ""))
                game = stream.get("game_name", "")
                title = stream.get("title", "")
                stream_id = str(stream.get("id") or "")
                for sub in db.get_enabled_by_twitch_user_id(uid):
                    sub = _sub_for_delivery(db, sub)
                    if is_category_watch_sub(sub):
                        continue
                    if not _wants_category_change_alert(sub):
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    if await _should_skip_ignored_alert(
                        sub, db, twitch, game, title, stream.get("game_id")
                    ):
                        continue
                    if _should_skip_category_filter(sub, stream.get("game_id")):
                        continue
                    if sub.delay_minutes > 0:
                        game_id = str(stream.get("game_id") or "")
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_category_notification,
                            when=sub.delay_minutes * 60,
                            data={
                                "sub_id": sub.id,
                                "stream_id": stream_id,
                                "vod_offset_seconds": _vod_offset_seconds(stream),
                            },
                            name=f"delay_cat_{sub.id}_{game_id}",
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_CATEGORY,
                        )
                        continue
                    text = _render_sub_template(
                        sub, username, game, title, twitch=twitch, stream=stream
                    )
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="category",
                        stream=stream,
                        stream_id=stream_id,
                        vod_offset_seconds=_vod_offset_seconds(stream),
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )
                for sub, meta in team_member_index.get(uid, []):
                    sub = _sub_for_delivery(db, sub)
                    if not _wants_category_change_alert(sub):
                        continue
                    if is_on_notify_cooldown(sub):
                        continue
                    if await _should_skip_ignored_alert(
                        sub, db, twitch, game, title, stream.get("game_id")
                    ):
                        continue
                    if _should_skip_category_filter(sub, stream.get("game_id")):
                        continue
                    if sub.delay_minutes > 0:
                        game_id = str(stream.get("game_id") or "")
                        schedule_alert_run_once(
                            context.job_queue,
                            _send_delayed_category_notification,
                            when=sub.delay_minutes * 60,
                            data={
                                "sub_id": sub.id,
                                "stream_id": stream_id,
                                "vod_offset_seconds": _vod_offset_seconds(stream),
                                "member_user_id": uid,
                                "team_name": meta.get("display_name") or "",
                                "team_member": str(username or ""),
                            },
                            name=f"delay_cat_{sub.id}_{game_id}",
                            replace_existing=True,
                            db=db,
                            kind=ALERT_JOB_CATEGORY,
                        )
                        continue
                    text = _render_sub_template(
                        sub,
                        username,
                        game,
                        title,
                        twitch=twitch,
                        stream=stream,
                        extra=_team_extra(meta, str(username or "")),
                    )
                    await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="category",
                        stream=stream,
                        stream_id=stream_id,
                        vod_offset_seconds=_vod_offset_seconds(stream),
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )
            _phase("alerts")
            # Stream preview: first send uses a thumbnail placeholder MP4, then
            # upgrades in the background; periodic refresh runs in check_stream_previews.
            persist_stream_poll_snapshot(db, context.application.bot_data)
            _phase("snapshot")

    if category_watch_subs:
        await _check_category_watch_alerts(context, category_watch_subs)
        _phase("category_watch")
    if external_subs:
        await _check_external_live_alerts(context, external_subs)
        _phase("external")
    if helix_ok:
        from health import note_check_streams_ok

        note_check_streams_ok()
    _log_duration()


def _note_external_probe_failure(uid: str, platform: str, exc: Exception) -> None:
    """Warn on a provider blip; log one error once a channel keeps failing."""
    n = _external_probe_failures.get(uid, 0) + 1
    _external_probe_failures[uid] = n
    if n < EXTERNAL_PROBE_ERROR_AFTER:
        logger.warning(
            "External live probe failed uid=%s platform=%s attempt=%d: %s",
            uid,
            platform,
            n,
            exc,
        )
    elif n == EXTERNAL_PROBE_ERROR_AFTER:
        logger.error(
            "External live probe failed uid=%s platform=%s %d polls in a row; "
            "go-live alerts for it wait until the probe recovers",
            uid,
            platform,
            n,
            exc_info=exc,
        )


def _note_external_probe_ok(uid: str) -> None:
    n = _external_probe_failures.pop(uid, 0)
    if n >= EXTERNAL_PROBE_ERROR_AFTER:
        logger.info("External live probe recovered uid=%s after %d failed polls", uid, n)


async def _check_external_live_alerts(
    context: ContextTypes.DEFAULT_TYPE, subs: list[Subscription]
) -> None:
    """Poll non-Twitch platforms for go-live / offline on standalone alerts."""
    import stream_platforms as sp
    from bot import _render_sub_template

    db: Database = context.application.bot_data["db"]
    last_live: dict[str, bool] = context.application.bot_data.setdefault("last_live", {})
    last_stream_ids: dict[str, str] = context.application.bot_data.setdefault(
        "last_stream_ids", {}
    )
    primed = bool(context.application.bot_data.get("last_live_primed"))

    by_uid: dict[str, list[Subscription]] = {}
    channels: dict[str, object] = {}
    for sub in subs:
        ch = sp.channel_from_subscription(
            stream_platform=getattr(sub, "stream_platform", "") or "",
            twitch_username=sub.twitch_username,
            twitch_user_id=sub.twitch_user_id,
            stream_url=getattr(sub, "stream_url", "") or "",
        )
        if ch is None:
            continue
        uid = sp.external_user_id(ch.platform, ch.channel_id)
        by_uid.setdefault(uid, []).append(sub)
        channels[uid] = ch

    if not by_uid:
        return

    def _probe() -> tuple[dict[str, dict], set[str]]:
        """Return (live_streams, unknown_uids).

        Stream ``id`` is the stable external uid for the whole online session —
        minute-bucket ids used to look like Helix restarts every poll.
        Probe failures land in ``unknown_uids`` so we do not flip live→offline.
        """
        out: dict[str, dict] = {}
        unknown: set[str] = set()
        for uid, ch in channels.items():
            try:
                online, stream_url = sp.external_live_state(ch)
            except Exception as exc:
                import multistream as ms

                # Backoff skips are the same 429/403 pause, not a new failed poll.
                if not isinstance(exc, ms.TikTokRateLimited):
                    _note_external_probe_failure(uid, getattr(ch, "platform", ""), exc)
                unknown.add(uid)
                continue
            _note_external_probe_ok(uid)
            if not online:
                continue
            login = (
                getattr(ch, "label", None) or getattr(ch, "channel_id", "") or ""
            ).strip()
            out[uid] = {
                "id": uid,
                "user_login": login,
                "user_name": login,
                "title": "",
                "game_name": "",
                "url": stream_url,
                "started_at": "",
            }
        return out, unknown

    live_streams, unknown_uids = await asyncio.to_thread(_probe)
    # Only update transitions for uids we successfully probed this tick.
    user_ids = [uid for uid in by_uid if uid not in unknown_uids]
    was_primed = primed
    went_live, went_offline = live_transitions(
        last_live, user_ids, live_streams, primed=primed
    )
    # External platforms have no Helix-style mid-session stream id; do not
    # treat a synthetic id change as a restart (that caused alert spam).
    for uid, stream in live_streams.items():
        sid = str(stream.get("id") or "")
        if sid:
            last_stream_ids[uid] = sid
    context.application.bot_data["last_live_primed"] = True

    for uid in went_offline:
        await unpin_stream_alert_messages(context.bot, db, uid)
        for sub in by_uid.get(uid, []):
            cancel_repeat_notify_jobs(context.job_queue, db, sub.id)

    for uid in went_live:
        stream = live_streams.get(uid)
        if not stream:
            continue
        ch = channels.get(uid)
        if ch is not None:
            stream = sp.enrich_external_live_stream(ch, stream)
            live_streams[uid] = stream
        username = stream.get("user_login") or stream.get("user_name") or ""
        game = stream.get("game_name") or ""
        title = stream.get("title") or ""
        stream_id = str(stream.get("id") or "")
        twitch = context.application.bot_data.get("twitch")
        from handlers.manual_alerts import bind_manual_alert_stream

        for sub in by_uid.get(uid, []):
            if bool(getattr(sub, "manual_template", False)):
                bind_manual_alert_stream(db, sub, stream_id)
        for sub in by_uid.get(uid, []):
            sub = _sub_for_delivery(db, sub)
            if not sub.notify_on_live:
                continue
            if is_on_notify_cooldown(sub):
                continue
            if await _should_skip_ignored_alert(
                sub, db, twitch, game, title, stream.get("game_id")
            ):
                continue
            if sub.delay_minutes > 0:
                schedule_delayed_live_notification(
                    context.job_queue,
                    sub_id=sub.id,
                    stream_id=stream_id,
                    delay_minutes=sub.delay_minutes,
                    db=db,
                )
                continue
            text = _render_sub_template(
                sub, username, game, title, twitch=twitch, stream=stream
            )
            await _send_notification(
                context.bot,
                db,
                sub,
                text,
                alert_type="live",
                stream=stream,
                twitch=twitch,
                bot_data=context.application.bot_data,
            )

    if not was_primed and not went_live and not went_offline:
        # Cold start: seed last_live without sending.
        pass
    persist_stream_poll_snapshot(db, context.application.bot_data)


def _parse_category_watch_live_ids(raw: str | None) -> set[str]:
    text = (raw or "").strip()
    if not text:
        return set()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return set()
    if not isinstance(data, list):
        return set()
    return {str(x).strip() for x in data if str(x).strip()}


async def _check_category_watch_alerts(
    context: ContextTypes.DEFAULT_TYPE, subs: list[Subscription]
) -> None:
    from telegram.constants import ParseMode

    from handlers.watch import _format_watch_suggestions

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    # Prevent overlapping check_streams ticks from double-sending the same digest.
    in_flight: set[int] = context.application.bot_data.setdefault(
        "category_watch_in_flight", set()
    )
    for sub in subs:
        if sub.id in in_flight:
            continue
        prefs = parse_category_watch_prefs(sub.category_watch_prefs)
        if category_watch_is_digest(prefs):
            continue
        if _category_watch_cooling_down(sub):
            continue
        if not prefs or not prefs.categories:
            continue
        in_flight.add(sub.id)
        try:
            pooled: list[dict] = []
            fetch_failed = False
            for cat in prefs.categories:
                try:
                    batch = await asyncio.to_thread(
                        twitch.get_streams_by_game,
                        cat["id"],
                        language=prefs.language,
                        first=100,
                    )
                except Exception:
                    fetch_failed = True
                    logger.exception(
                        "category watch fetch failed sub=%s game_id=%s",
                        sub.id,
                        cat.get("id"),
                    )
                    continue
                pooled.extend(batch)
            if fetch_failed:
                # Incomplete Helix view — do not notify or rewrite live state.
                continue
            filtered = filter_streams_for_watch(
                pooled,
                min_viewers=prefs.min_viewers,
                max_viewers=prefs.max_viewers,
                exclude_mature=prefs.exclude_mature,
                tags=prefs.tags,
            )
            by_uid: dict[str, dict] = {}
            for stream in filtered:
                uid = str(stream.get("user_id") or "").strip()
                if uid and uid not in by_uid:
                    by_uid[uid] = stream
            current_uids = set(by_uid)
            prev_uids = _parse_category_watch_live_ids(sub.category_watch_live_ids)
            if not sub.category_watch_primed:
                db.set_category_watch_live_state(
                    sub.id, sorted(current_uids), primed=True
                )
                continue
            # Empty result while we tracked live IDs: treat as flaky Helix, keep state.
            if prev_uids and not current_uids:
                logger.info(
                    "category watch empty poll sub=%s; keeping %s live id(s)",
                    sub.id,
                    len(prev_uids),
                )
                continue
            new_streams = [by_uid[uid] for uid in (current_uids - prev_uids)]
            new_streams.sort(
                key=lambda s: int(s.get("viewer_count") or 0), reverse=True
            )
            batch = new_streams[:_WATCH_CATEGORY_NOTIFY_CAP]
            if batch:
                # Claim IDs before send so a concurrent tick cannot re-notify them.
                db.set_category_watch_live_state(
                    sub.id, sorted(current_uids), primed=True
                )
                lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
                text = _format_watch_suggestions(
                    batch, prefs, lang, db=db, include_prefs=True
                )
                ok = await _send_notification(
                    context.bot,
                    db,
                    sub,
                    text,
                    alert_type="live",
                    stream=None,
                    twitch=twitch,
                    parse_mode=ParseMode.HTML,
                    bot_data=context.application.bot_data,
                )
                if ok:
                    apply_category_watch_cooldown(db, sub)
            else:
                db.set_category_watch_live_state(
                    sub.id, sorted(current_uids), primed=True
                )
        finally:
            in_flight.discard(sub.id)


_CW_DIGEST_PAGES_KEY = "category_watch_digest_pages"


def _store_category_watch_digest_pages(
    application: Application,
    user_id: int,
    *,
    streams: list[dict],
    prefs,
    lang: str,
) -> None:
    store = application.bot_data.setdefault(_CW_DIGEST_PAGES_KEY, {})
    store[int(user_id)] = {
        "streams": list(streams),
        "prefs": prefs,
        "lang": lang,
    }


async def _send_category_watch_digest_page(
    bot,
    db: Database,
    *,
    chat_id: int,
    user_id: int,
    streams: list[dict],
    prefs,
    lang: str,
    offset: int,
    application: Application | None = None,
    thread_id: int | None = None,
) -> None:
    from telegram.constants import ParseMode

    from handlers.watch import _format_watch_suggestions
    from i18n import category_watch_digest_more_keyboard

    if offset < 0:
        offset = 0
    chunk = streams[offset : offset + _WATCH_CATEGORY_NOTIFY_CAP]
    if not chunk:
        return
    next_offset = offset + len(chunk)
    has_more = next_offset < len(streams)
    text = _format_watch_suggestions(
        chunk,
        prefs,
        lang,
        db=db,
        header_key="category_watch_digest_header",
        include_prefs=offset == 0,
    )
    markup = (
        category_watch_digest_more_keyboard(lang, next_offset) if has_more else None
    )
    thread_kwargs: dict = {}
    if thread_id:
        thread_kwargs["message_thread_id"] = thread_id
    await bot.send_message(
        chat_id,
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
        **thread_kwargs,
    )
    if application is not None and has_more:
        _store_category_watch_digest_pages(
            application, user_id, streams=streams, prefs=prefs, lang=lang
        )


async def check_category_watch_digest(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hourly digest for category-watch subscriptions with delivery=digest."""
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    subs = [
        s
        for s in db.get_enabled_category_watch_subscriptions()
        if category_watch_is_digest(parse_category_watch_prefs(s.category_watch_prefs))
    ]
    in_flight: set[int] = context.application.bot_data.setdefault(
        "category_watch_digest_in_flight", set()
    )
    for sub in subs:
        if sub.id in in_flight:
            continue
        if db.is_bot_blocked(sub.owner_id) or _user_notifications_paused(
            db, sub.owner_id
        ):
            continue
        prefs = parse_category_watch_prefs(sub.category_watch_prefs)
        if not prefs or not prefs.categories:
            continue
        in_flight.add(sub.id)
        try:
            pooled: list[dict] = []
            fetch_failed = False
            for cat in prefs.categories:
                try:
                    batch = await asyncio.to_thread(
                        twitch.get_streams_by_game,
                        cat["id"],
                        language=prefs.language,
                        first=100,
                    )
                except Exception:
                    fetch_failed = True
                    logger.exception(
                        "category watch digest fetch failed sub=%s game_id=%s",
                        sub.id,
                        cat.get("id"),
                    )
                    continue
                pooled.extend(batch)
            if fetch_failed:
                continue
            filtered = filter_streams_for_watch(
                pooled,
                min_viewers=prefs.min_viewers,
                max_viewers=prefs.max_viewers,
                exclude_mature=prefs.exclude_mature,
                tags=prefs.tags,
            )
            by_uid: dict[str, dict] = {}
            for stream in filtered:
                uid = str(stream.get("user_id") or "").strip()
                if uid and uid not in by_uid:
                    by_uid[uid] = stream
            current_uids = set(by_uid)
            prev_uids = _parse_category_watch_live_ids(sub.category_watch_live_ids)
            if not sub.category_watch_primed:
                db.set_category_watch_live_state(
                    sub.id, sorted(current_uids), primed=True
                )
                continue
            if prev_uids and not current_uids:
                continue
            new_streams = [by_uid[uid] for uid in (current_uids - prev_uids)]
            new_streams.sort(
                key=lambda s: int(s.get("viewer_count") or 0), reverse=True
            )
            db.set_category_watch_live_state(
                sub.id, sorted(current_uids), primed=True
            )
            if not new_streams:
                continue
            lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
            from dm_topics import resolve_alert_thread_id

            thread_id = await resolve_alert_thread_id(
                context.bot, db, sub, "game"
            )
            try:
                await _send_category_watch_digest_page(
                    context.bot,
                    db,
                    chat_id=sub.chat_id,
                    user_id=sub.owner_id,
                    streams=new_streams,
                    prefs=prefs,
                    lang=lang,
                    offset=0,
                    application=context.application,
                    thread_id=thread_id,
                )
            except Forbidden:
                from handlers.delivery import apply_user_blocked

                apply_user_blocked(
                    db, sub.owner_id, source="category_watch_digest"
                )
            except Exception:
                logger.exception(
                    "category watch digest send failed sub=%s owner=%s",
                    sub.id,
                    sub.owner_id,
                )
        finally:
            in_flight.discard(sub.id)


async def on_category_watch_digest_more(
    update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    data = (query.data or "").strip()
    try:
        offset = int(data.rsplit(":", 1)[-1])
    except ValueError:
        return
    user_id = query.from_user.id
    store = context.application.bot_data.get(_CW_DIGEST_PAGES_KEY) or {}
    entry = store.get(int(user_id))
    if not isinstance(entry, dict):
        return
    streams = list(entry.get("streams") or [])
    prefs = entry.get("prefs")
    lang = entry.get("lang") or DEFAULT_LOCALE
    if not streams or prefs is None:
        return
    db: Database = context.application.bot_data["db"]
    try:
        await query.edit_message_reply_markup(None)
    except BadRequest:
        pass
    from dm_topics import resolve_user_topic_thread

    thread_id = await resolve_user_topic_thread(
        context.bot, db, user_id, "game", lang=lang
    )
    await _send_category_watch_digest_page(
        context.bot,
        db,
        chat_id=query.message.chat_id if query.message else user_id,
        user_id=user_id,
        streams=streams,
        prefs=prefs,
        lang=lang,
        offset=offset,
        application=context.application,
        thread_id=thread_id,
    )


def _parse_segment_start(segment: dict) -> datetime | None:
    raw = segment.get("start_time")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def check_schedule_reminders(context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot import _render_sub_template
    from schedule_cancel import (
        build_schedule_day_map,
        find_emptied_schedule_days,
        resolve_schedule_tz,
        schedule_cancel_suppressed,
        schedule_reminder_blocked_for_day,
        schedule_reminder_poll_stop_before,
        segment_day_key,
        segment_description,
        segment_game_or_title,
    )

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    user_ids = db.get_unique_schedule_reminder_twitch_ids()
    if not user_ids:
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)
        return
    now = datetime.now(timezone.utc)
    for uid in user_ids:
        subs = db.get_enabled_by_twitch_user_id(uid)
        max_remind = max(
            (int(s.schedule_reminder_minutes or 0) for s in subs),
            default=0,
        )
        stop_before = schedule_reminder_poll_stop_before(
            now, extra_minutes=max_remind
        )
        try:
            schedule = await asyncio.to_thread(
                twitch.get_channel_schedule,
                uid,
                stop_before=stop_before,
            )
        except Exception:
            logger.exception("Twitch schedule poll failed for %s", uid)
            continue
        if TwitchClient.vacation_active(schedule.get("vacation"), now=now):
            # Keep day baseline fresh so vacation exit does not look like cancels.
            try:
                current_days = build_schedule_day_map(
                    schedule.get("segments") or [],
                    now=now,
                    tz_name=str(schedule.get("broadcaster_timezone") or "") or "UTC",
                )
                db.set_schedule_day_snapshot(uid, current_days)
            except Exception:
                logger.exception(
                    "Schedule day snapshot update failed during vacation for %s", uid
                )
            continue
        segments = schedule.get("segments") or []
        tz_name = str(schedule.get("broadcaster_timezone") or "") or "UTC"
        current_days = build_schedule_day_map(
            segments, now=now, tz_name=tz_name
        )
        previous_days = db.get_schedule_day_snapshot(uid)
        suppress_cancel = schedule_cancel_suppressed(
            context.application.bot_data, uid
        )
        emptied = (
            []
            if suppress_cancel
            else find_emptied_schedule_days(
                previous_days, current_days, now=now, tz_name=tz_name
            )
        )
        db.set_schedule_day_snapshot(uid, current_days)

        for sub in subs:
            sub = _sub_for_delivery(db, sub)
            if (
                emptied
                and getattr(sub, "notify_on_schedule_cancel", False)
                and (getattr(sub, "schedule_cancel_template", "") or "").strip()
            ):
                try:
                    notified = json.loads(
                        getattr(sub, "schedule_cancel_notified_days", None) or "[]"
                    )
                except (TypeError, json.JSONDecodeError):
                    notified = []
                if not isinstance(notified, list):
                    notified = []
                notified_set = {str(x) for x in notified}
                for day, prev_segs in emptied:
                    if day in notified_set:
                        continue
                    first = prev_segs[0] if prev_segs else {}
                    template = (sub.schedule_cancel_template or "").strip()
                    if not template:
                        continue
                    from types import SimpleNamespace

                    cancel_sub = SimpleNamespace(**{**sub.__dict__})
                    cancel_sub.message_template = template
                    title = str(first.get("title") or "").strip() or "—"
                    game = segment_game_or_title(first)
                    sched_desc = segment_description(first) or "—"
                    cover_stream = {
                        "game_id": "",
                        "game_name": game,
                        "category": {"name": game} if game else {},
                    }
                    text = _render_sub_template(
                        cancel_sub,
                        sub.twitch_username,
                        game,
                        title,
                        twitch=twitch,
                        stream=cover_stream,
                        extra={
                            "date": day,
                            "minutes": "",
                            "schedule_description": sched_desc,
                        },
                    )
                    ok = await _send_notification(
                        context.bot,
                        db,
                        sub,
                        text,
                        alert_type="schedule_cancel",
                        stream=cover_stream,
                        twitch=twitch,
                        bot_data=context.application.bot_data,
                    )
                    if ok:
                        db.mark_schedule_cancel_notified(sub.id, day)
                        notified_set.add(day)

            remind_before = int(sub.schedule_reminder_minutes or 0)
            if remind_before <= 0:
                continue
            sched_tz = resolve_schedule_tz(tz_name)
            for segment in segments:
                if segment.get("canceled_until"):
                    continue
                seg_id = str(segment.get("id") or "")
                if not seg_id or seg_id == sub.last_schedule_reminder_segment_id:
                    continue
                start = _parse_segment_start(segment)
                if start is None or start <= now:
                    continue
                seg_day = segment_day_key(start, sched_tz)
                if schedule_reminder_blocked_for_day(
                    block_repeats=bool(
                        getattr(sub, "schedule_reminder_block_repeats", False)
                    ),
                    last_day=getattr(sub, "last_schedule_reminder_day", None),
                    segment_day=seg_day,
                ):
                    continue
                minutes_left = int((start - now).total_seconds() // 60)
                if minutes_left > remind_before:
                    continue
                username = sub.twitch_username
                title = str(segment.get("title") or "").strip() or "—"
                category = segment.get("category") or {}
                # No Twitch category → publish segment title as {game} (as on schedule).
                game = segment_game_or_title(segment)
                sched_desc = segment_description(segment) or "—"
                template = (sub.message_template or "").strip()
                if not template:
                    continue
                # Schedule category → stream-shaped fields for {game_description}/
                # {game_igdb}/{game_steam} and game-cover resolve.
                cover_stream = {
                    "game_id": (
                        str(category.get("id") or "")
                        if isinstance(category, dict)
                        else ""
                    ),
                    "game_name": game,
                    "category": category if isinstance(category, dict) else {},
                }
                text = _render_sub_template(
                    sub,
                    username,
                    game,
                    title,
                    twitch=twitch,
                    stream=cover_stream,
                    extra={
                        "minutes": str(max(1, minutes_left)),
                        "schedule_description": sched_desc,
                    },
                )
                ok = await _send_notification(
                    context.bot,
                    db,
                    sub,
                    text,
                    alert_type="schedule",
                    stream=cover_stream,
                    twitch=twitch,
                    bot_data=context.application.bot_data,
                )
                if not ok:
                    continue
                db.set_last_schedule_reminder_segment(sub.id, seg_id, day=seg_day)
                break

    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(context.application.job_queue, db)


def needs_live_game_recheck(game: str, delay_minutes: int) -> bool:
    """True when live alert should wait briefly for Helix to fill game_name."""
    return int(delay_minutes or 0) <= 0 and not (game or "").strip()


def _live_title_pending(sub: Subscription, title: str, stream_id: str = "") -> bool:
    """True when the live template shows {name} but Helix title is still empty."""
    if (title or "").strip():
        return False
    from handlers.manual_alerts import active_manual_template

    template = active_manual_template(sub, stream_id) or (
        sub.message_template or ""
    )
    return "{name}" in template


def build_stream_poll_snapshot(bot_data: dict) -> dict:
    """JSON-serializable poll maps for restart recovery."""
    last_live = bot_data.get("last_live") or {}
    last_stream_ids = bot_data.get("last_stream_ids") or {}
    last_games = bot_data.get("last_games") or {}
    last_game_names = bot_data.get("last_game_names") or {}
    last_streams = bot_data.get("last_streams") or {}
    refresh_at = bot_data.get("stream_preview_refresh_at") or {}
    preview_refresh_at: dict[str, float] = {}
    if isinstance(refresh_at, dict):
        for k, v in refresh_at.items():
            try:
                sid = int(k)
                ts = float(v)
            except (TypeError, ValueError):
                continue
            if sid > 0 and ts > 0:
                preview_refresh_at[str(sid)] = ts
    return {
        "last_live": {str(k): bool(v) for k, v in last_live.items()},
        "last_stream_ids": {str(k): str(v or "") for k, v in last_stream_ids.items()},
        "last_games": {str(k): str(v or "") for k, v in last_games.items()},
        "last_game_names": {str(k): str(v or "") for k, v in last_game_names.items()},
        "last_streams": {
            str(k): dict(v) for k, v in last_streams.items() if isinstance(v, dict)
        },
        # Keep 30-min preview cadence across deploys (missing → due immediately).
        "stream_preview_refresh_at": preview_refresh_at,
    }


def apply_stream_poll_snapshot(bot_data: dict, payload: dict | None) -> bool:
    """Restore poll maps from DB. Returns True when primed (non-empty restore)."""
    if not isinstance(payload, dict) or not payload:
        bot_data["last_live"] = {}
        bot_data["last_stream_ids"] = {}
        bot_data["last_games"] = {}
        bot_data["last_game_names"] = {}
        bot_data["last_streams"] = {}
        bot_data["stream_preview_refresh_at"] = {}
        bot_data["last_live_primed"] = False
        return False
    raw_live = payload.get("last_live")
    last_live = (
        {str(k): bool(v) for k, v in raw_live.items()}
        if isinstance(raw_live, dict)
        else {}
    )
    raw_sids = payload.get("last_stream_ids")
    last_stream_ids = (
        {str(k): str(v or "") for k, v in raw_sids.items()}
        if isinstance(raw_sids, dict)
        else {}
    )
    raw_games = payload.get("last_games")
    last_games = (
        {str(k): str(v or "") for k, v in raw_games.items()}
        if isinstance(raw_games, dict)
        else {}
    )
    raw_names = payload.get("last_game_names")
    last_game_names = (
        {str(k): str(v or "") for k, v in raw_names.items()}
        if isinstance(raw_names, dict)
        else {}
    )
    raw_streams = payload.get("last_streams")
    last_streams = (
        {
            str(k): dict(v)
            for k, v in raw_streams.items()
            if isinstance(v, dict)
        }
        if isinstance(raw_streams, dict)
        else {}
    )
    raw_refresh = payload.get("stream_preview_refresh_at")
    preview_refresh_at: dict[int, float] = {}
    if isinstance(raw_refresh, dict):
        for k, v in raw_refresh.items():
            try:
                sid = int(k)
                ts = float(v)
            except (TypeError, ValueError):
                continue
            if sid > 0 and ts > 0:
                preview_refresh_at[sid] = ts
    bot_data["last_live"] = last_live
    bot_data["last_stream_ids"] = last_stream_ids
    bot_data["last_games"] = last_games
    bot_data["last_game_names"] = last_game_names
    bot_data["last_streams"] = last_streams
    bot_data["stream_preview_refresh_at"] = preview_refresh_at
    primed = bool(last_live or last_stream_ids or last_games or last_streams)
    bot_data["last_live_primed"] = primed
    return primed


def persist_stream_poll_snapshot(db: Database, bot_data: dict) -> None:
    db.set_stream_poll_snapshot(build_stream_poll_snapshot(bot_data))


def stream_id_restart_uids(
    *,
    primed: bool,
    live_streams: dict[str, dict],
    last_stream_ids: dict[str, str],
    went_live: list[str],
) -> list[str]:
    """Live channels whose Helix stream id changed without an offline gap."""
    if not primed:
        return []
    went = set(went_live)
    out: list[str] = []
    for uid, stream in live_streams.items():
        if uid in went:
            continue
        old_sid = str(last_stream_ids.get(uid) or "")
        new_sid = str(stream.get("id") or "")
        if old_sid and new_sid and old_sid != new_sid:
            out.append(uid)
    return out


def live_transitions(
    last_live: dict[str, bool],
    user_ids: list[str],
    live_ids: set[str] | dict,
    *,
    primed: bool,
) -> tuple[list[str], list[str]]:
    """Update last_live; return (went_live, went_offline) when primed."""
    went_live: list[str] = []
    went_offline: list[str] = []
    for uid in user_ids:
        is_live = uid in live_ids
        was_live = last_live.get(uid, False)
        if primed:
            if is_live and not was_live:
                went_live.append(uid)
            if was_live and not is_live:
                went_offline.append(uid)
        last_live[uid] = is_live
    return went_live, went_offline


def end_cover_stream(
    *,
    game_id: str = "",
    game_name: str = "",
) -> dict[str, str] | None:
    """Stream-shaped payload for end-alert game cover / {game} from last known category."""
    gid = str(game_id or "").strip()
    gname = str(game_name or "").strip()
    if not gid and (not gname or gname == "—"):
        return None
    return {"game_id": gid, "game_name": gname}


def _offline_end_stream(
    uid: str,
    *,
    last_streams: dict[str, dict],
    last_games: dict[str, str],
    last_game_names: dict[str, str],
) -> dict | None:
    snap = last_streams.get(uid)
    if snap:
        return dict(snap)
    return end_cover_stream(
        game_id=last_games.get(uid, ""),
        game_name=last_game_names.get(uid, ""),
    )


def _end_stream_from_job(job_data: dict) -> dict | None:
    raw = job_data.get("stream_snapshot")
    if isinstance(raw, dict) and raw:
        return dict(raw)
    return end_cover_stream(
        game_id=str(job_data.get("game_id") or ""),
        game_name=str(job_data.get("game_name") or ""),
    )


def _end_alert_template_args(
    sub: Subscription,
    end_stream: dict | None,
    lang: str = DEFAULT_LOCALE,
) -> tuple[str, str, str, dict[str, str] | None]:
    username = str((end_stream or {}).get("user_login") or sub.twitch_username)
    game = str((end_stream or {}).get("game_name") or "").strip() or "—"
    title = str((end_stream or {}).get("title") or "").strip() or "—"
    extra: dict[str, str] = {}
    mins = stream_duration_minutes(end_stream)
    if mins != "—":
        extra["minutes"] = mins
        extra["duration"] = format_duration_hm(int(mins), lang)
    return username, game, title, extra or None


def _with_top_donations_suffix(
    db: Database,
    sub: Subscription,
    text: str,
    end_stream: dict | None,
) -> str:
    if not getattr(sub, "top_donations", False):
        return text
    import beta as beta_features
    import donationalerts as da

    if not beta_features.is_enabled(db, sub.owner_id, da.BETA_FEATURE_ID):
        return text
    tmpl = str(getattr(sub, "top_donations_template", "") or "").strip()
    if not tmpl:
        return text
    # Donor name/currency are API-controlled: escape them for the parse mode
    # the alert will be sent with (same detection as delivery.py).
    escape = None
    message_template = str(getattr(sub, "message_template", "") or "")
    from rich_template import escape_rich_markdown, template_uses_rich_markdown
    from twitch import template_uses_html

    if template_uses_rich_markdown(message_template):
        escape = escape_rich_markdown
    elif template_uses_html(message_template):
        import html as _html

        escape = _html.escape
    try:
        block = da.build_top_donations_suffix(
            db, sub.owner_id, tmpl, end_stream, escape=escape
        )
    except Exception:
        logger.exception("top donations append failed for sub %s", sub.id)
        return text
    if not block:
        return text
    return f"{text.rstrip()}\n\n{block}"


_CATEGORY_MARKS_RETENTION_DAYS = 60  # max VOD availability window on Twitch


def _record_stream_category_marks(
    db,
    *,
    went_live,
    stream_restarts,
    category_changed,
    live_streams,
    prev_game_names,
    now_iso: str,
    bot_data=None,
) -> None:
    """Persist broadcast category start/change marks (Proxy VOD chapters).

    Best effort: marks exist only for broadcasts the poller actually saw,
    and change times are poll-detection times (accurate to the poll
    interval). Prunes marks older than the retention window hourly.
    """
    try:
        for uid in dict.fromkeys([*went_live, *stream_restarts]):
            stream = live_streams.get(uid) or {}
            if not stream.get("id"):
                continue
            db.add_stream_category_mark(
                twitch_user_id=str(uid),
                login=str(stream.get("user_login") or ""),
                stream_id=str(stream.get("id") or ""),
                kind="start",
                marked_at=str(stream.get("started_at") or now_iso),
                game_id=str(stream.get("game_id") or ""),
                game_name=str(stream.get("game_name") or ""),
            )
        for uid in category_changed:
            stream = live_streams.get(uid) or {}
            if not stream.get("id"):
                continue
            db.add_stream_category_mark(
                twitch_user_id=str(uid),
                login=str(stream.get("user_login") or ""),
                stream_id=str(stream.get("id") or ""),
                kind="change",
                marked_at=now_iso,
                game_id=str(stream.get("game_id") or ""),
                game_name=str(stream.get("game_name") or ""),
                prev_game_name=str(prev_game_names.get(uid) or ""),
            )
        if bot_data is not None:
            last = float(bot_data.get("category_marks_pruned_ts") or 0)
            if time.time() - last > 3600:
                bot_data["category_marks_pruned_ts"] = time.time()
                cutoff = (
                    datetime.now(timezone.utc)
                    - timedelta(days=_CATEGORY_MARKS_RETENTION_DAYS)
                ).isoformat()
                db.prune_stream_category_marks(cutoff)
    except Exception:
        logger.exception("stream category marks failed")


def category_change_events(
    last_games: dict[str, str],
    user_ids: list[str],
    live_streams: dict[str, dict],
    *,
    primed: bool,
    last_game_names: dict[str, str] | None = None,
) -> list[str]:
    """Update last_games (and optional last_game_names); return uids whose game_id changed while live."""
    changed: list[str] = []
    for uid in user_ids:
        if uid not in live_streams:
            last_games.pop(uid, None)
            if last_game_names is not None:
                last_game_names.pop(uid, None)
            continue
        stream = live_streams[uid]
        game_id = str(stream.get("game_id") or "")
        if last_game_names is not None:
            last_game_names[uid] = str(stream.get("game_name") or "")
        prev = last_games.get(uid)
        if primed and prev is not None and game_id != prev:
            changed.append(uid)
        last_games[uid] = game_id
    return changed
