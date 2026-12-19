"""Start/stop optional JobQueue timers when nobody needs them."""
from __future__ import annotations

import asyncio
import logging
import time

from telegram.ext import JobQueue

import metrics
from db import Database

logger = logging.getLogger(__name__)

# One second short of the interval: a pass that ends in time is never cut, and only
# a pass that runs into its last second loses its tail instead of the next tick.
JOB_BUDGET_MARGIN_SECONDS = 1.0


def job_budget_seconds(interval_seconds: float) -> float:
    """Wall-clock budget for one run of a job that repeats every interval_seconds."""
    return float(interval_seconds) - JOB_BUDGET_MARGIN_SECONDS


def leader_job(callback):
    """Run a bare job callback only on the active blue/green color."""

    async def _wrapped(context):
        from config import is_job_leader

        if not is_job_leader():
            return None
        return await callback(context)

    _wrapped.__name__ = getattr(callback, "__name__", "leader_job")
    return _wrapped


def run_leader_once(
    job_queue,
    callback,
    *,
    when: float,
    data: dict,
    name: str,
    job_kwargs: dict | None = None,
) -> None:
    """Keep a one-shot pending until this color leads, then run it once."""
    options = dict(job_kwargs or {})

    async def _run(context) -> None:
        from config import is_job_leader

        if not is_job_leader():
            job_queue.run_once(
                _run,
                when=1.0,
                data=data,
                name=name,
                job_kwargs=options,
            )
            return
        await callback(context)

    job_queue.run_once(
        _run,
        when=when,
        data=data,
        name=name,
        job_kwargs=options,
    )


def run_job_with_budget(job_id: str, interval_seconds: float, callback):
    """Wrap a job callback so one tick cannot outlive the interval that started it."""
    budget = job_budget_seconds(interval_seconds)

    def _log_run(outcome: str, started: float) -> None:
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        cut = outcome == "timed_out"
        logger.log(
            logging.INFO if outcome == "ok" else logging.WARNING,
            "job run job=%s outcome=%s elapsed_ms=%s budget_s=%.1f cut=%s",
            job_id,
            outcome,
            elapsed_ms,
            budget,
            cut,
            extra={
                "job": job_id,
                "outcome": outcome,
                "elapsed_ms": elapsed_ms,
                "budget_s": round(budget, 1),
                "cut": cut,
            },
        )

    async def _run(context) -> None:
        from config import is_job_leader

        if not is_job_leader():
            return None
        started = time.perf_counter()
        deadline = asyncio.timeout(budget)
        try:
            async with deadline:
                await callback(context)
        except TimeoutError:
            # Only the deadline of this run is a cut; a timeout the job raised itself
            # travels on to the caller as an error like any other.
            if not deadline.expired():
                _log_run("error", started)
                raise
            _log_run("timed_out", started)
            metrics.record_job(job_id, "timed_out", time.perf_counter() - started)
        except Exception:
            _log_run("error", started)
            raise
        else:
            _log_run("ok", started)

    return _run


JOB_TWITCH_SYNC = "twitch_follows_sync"
JOB_STEAM_SYNC = "steam_library_sync"
JOB_PREMIUM_TWITCH = "premium_twitch_refresh"
JOB_DROPS = "drops_check"
JOB_GIVEAWAYS = "giveaways_digest"
JOB_GIVEAWAYS_STARTUP = "giveaways_digest_startup"
JOB_FACEIT = "faceit_matches"
JOB_CATEGORY_WATCH_DIGEST = "category_watch_digest"
JOB_SCHEDULE_REMINDERS = "schedule_reminders"
JOB_FOLLOW_MONITOR = "follow_monitor_sync"
JOB_CHANNEL_STATS = "channel_stats_poll"
JOB_CHECK_STREAMS = "check_streams"
JOB_STREAM_PREVIEWS = "check_stream_previews"
JOB_RGG_LIVE_UPDATES = "check_rgg_live_updates"


def install_scheduler_visibility(job_queue: JobQueue | None) -> None:
    """Log when APScheduler skips/misses jobs (max_instances backlog)."""
    if job_queue is None:
        return
    try:
        from apscheduler.events import (  # noqa: PLC0415
            EVENT_JOB_MAX_INSTANCES,
            EVENT_JOB_MISSED,
        )
    except ImportError:
        return

    def _on_event(event) -> None:
        job_id = getattr(event, "job_id", None) or "?"
        code = getattr(event, "code", None)
        if code == EVENT_JOB_MAX_INSTANCES:
            logger.warning(
                "scheduler skipped job=%s reason=max_instances "
                "(previous run still active — backlog)",
                job_id,
            )
        elif code == EVENT_JOB_MISSED:
            logger.warning(
                "scheduler missed job=%s reason=misfire",
                job_id,
            )
        else:
            return
        metrics.record_job_skip(
            job_id,
            "max_instances" if code == EVENT_JOB_MAX_INSTANCES else "misfire",
        )

    job_queue.scheduler.add_listener(
        _on_event, EVENT_JOB_MAX_INSTANCES | EVENT_JOB_MISSED
    )


def ensure_daily_job(
    job_queue: JobQueue | None,
    *,
    name: str,
    callback,
    when,
    enabled: bool,
) -> None:
    if job_queue is None:
        return
    existing = list(job_queue.get_jobs_by_name(name))
    if enabled and not existing:
        job_queue.run_daily(
            run_job_with_budget(
                name, 24 * 3600, metrics.instrument_job(name, callback)
            ),
            time=when,
            name=name,
            job_kwargs={
                "id": name,
                "replace_existing": True,
                "max_instances": 1,
                "coalesce": True,
                "misfire_grace_time": 24 * 3600,
            },
        )
    elif not enabled:
        for job in existing:
            job.schedule_removal()


def schedule_giveaways_digest_startup(job_queue: JobQueue | None, db: Database) -> None:
    """Catch up a missed daily slot after restart; skip if this slot already ran."""
    if job_queue is None or not db.has_any_giveaways_work():
        return
    from handlers.giveaways import check_giveaways_digest

    job_queue.run_once(
        run_job_with_budget(
            JOB_GIVEAWAYS_STARTUP,
            24 * 3600,
            metrics.instrument_job(JOB_GIVEAWAYS_STARTUP, check_giveaways_digest),
        ),
        when=180,
        name=JOB_GIVEAWAYS_STARTUP,
        job_kwargs={
            "id": JOB_GIVEAWAYS_STARTUP,
            "replace_existing": True,
            "max_instances": 1,
            "misfire_grace_time": 600,
        },
    )


def ensure_repeating_job(
    job_queue: JobQueue | None,
    *,
    name: str,
    callback,
    interval: float,
    first: float,
    enabled: bool,
) -> None:
    if job_queue is None:
        return
    existing = list(job_queue.get_jobs_by_name(name))
    if enabled and not existing:
        grace = max(30, int(interval))
        job_queue.run_repeating(
            run_job_with_budget(
                name, interval, metrics.instrument_job(name, callback)
            ),
            interval=interval,
            first=first,
            name=name,
            job_kwargs={
                "id": name,
                "replace_existing": True,
                "max_instances": 1,
                "coalesce": True,
                "misfire_grace_time": grace,
            },
        )
    elif not enabled:
        for job in existing:
            job.schedule_removal()


def sync_optional_jobs(job_queue: JobQueue | None, db: Database) -> None:
    """Enable per-user jobs only while someone needs them."""
    from config import CHECK_INTERVAL, SCHEDULE_CHECK_INTERVAL
    from handlers.drops import check_drops
    from handlers.channel_stats import SAMPLE_INTERVAL_SEC, poll_channel_stats
    from handlers.follow_monitor import sync_follow_monitors
    from handlers.giveaways import GIVEAWAYS_DIGEST_TIME_UTC, check_giveaways_digest
    from handlers.notifications import check_schedule_reminders
    from handlers.stream_schedule import (
        VACATION_AUTO_JOB_NAME,
        _VACATION_AUTO_INTERVAL_SEC,
        process_vacation_auto_exits,
        restore_deferred_schedule_jobs,
    )
    from handlers.steam_library import sync_steam_libraries
    from handlers.subscriptions import sync_twitch_follows
    from igdb_dumps import ensure_igdb_dump_job
    from premium_handlers import refresh_premium_twitch_job

    ensure_igdb_dump_job(job_queue, db)
    ensure_repeating_job(
        job_queue,
        name=JOB_TWITCH_SYNC,
        callback=sync_twitch_follows,
        interval=3600,
        first=90,
        enabled=db.has_any_periodic_twitch_sync(),
    )
    ensure_repeating_job(
        job_queue,
        name=JOB_STEAM_SYNC,
        callback=sync_steam_libraries,
        interval=3600,
        first=110,
        enabled=db.has_any_periodic_steam_sync(),
    )
    ensure_repeating_job(
        job_queue,
        name=JOB_FOLLOW_MONITOR,
        callback=sync_follow_monitors,
        interval=3600,
        first=150,
        enabled=db.has_any_enabled_follow_monitor(),
    )
    ensure_repeating_job(
        job_queue,
        name=JOB_CHANNEL_STATS,
        callback=poll_channel_stats,
        interval=SAMPLE_INTERVAL_SEC,
        first=180,
        enabled=db.has_any_enabled_channel_stats(),
    )
    ensure_repeating_job(
        job_queue,
        name=JOB_PREMIUM_TWITCH,
        callback=refresh_premium_twitch_job,
        interval=3600,
        first=120,
        enabled=bool(db.list_premium_twitch_user_ids()),
    )
    ensure_repeating_job(
        job_queue,
        name=JOB_DROPS,
        callback=check_drops,
        interval=max(900, CHECK_INTERVAL * 6),
        first=120,
        enabled=db.has_any_drops_work(),
    )
    giveaways_on = db.has_any_giveaways_work()
    ensure_daily_job(
        job_queue,
        name=JOB_GIVEAWAYS,
        callback=check_giveaways_digest,
        when=GIVEAWAYS_DIGEST_TIME_UTC,
        enabled=giveaways_on,
    )
    if not giveaways_on and job_queue is not None:
        for job in job_queue.get_jobs_by_name(JOB_GIVEAWAYS_STARTUP):
            job.schedule_removal()
    from config import FACEIT_FEATURE_ENABLED
    from handlers.faceit_matches import check_faceit_matches

    ensure_repeating_job(
        job_queue,
        name=JOB_FACEIT,
        callback=check_faceit_matches,
        interval=max(120, CHECK_INTERVAL * 2),
        first=200,
        enabled=bool(FACEIT_FEATURE_ENABLED) and db.has_any_faceit_work(),
    )
    from handlers.notifications import check_category_watch_digest

    ensure_repeating_job(
        job_queue,
        name=JOB_CATEGORY_WATCH_DIGEST,
        callback=check_category_watch_digest,
        interval=3600,
        first=210,
        enabled=db.has_any_category_watch_digest(),
    )
    ensure_repeating_job(
        job_queue,
        name=JOB_SCHEDULE_REMINDERS,
        callback=check_schedule_reminders,
        interval=SCHEDULE_CHECK_INTERVAL,
        first=25,
        enabled=bool(db.get_unique_schedule_reminder_twitch_ids()),
    )
    ensure_repeating_job(
        job_queue,
        name=VACATION_AUTO_JOB_NAME,
        callback=process_vacation_auto_exits,
        interval=_VACATION_AUTO_INTERVAL_SEC,
        first=10,
        enabled=db.has_any_vacation_auto_exit(),
    )
    # Deferred week publishes are one-shot run_once jobs (Monday), not a poller.
    restore_deferred_schedule_jobs(job_queue, db)
