from __future__ import annotations

import json
import logging
import os
import queue
import random
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .models import (
    DEAL_CUT_UNSET,
    WATCH_MAX_FILTERS,
    AlertDeliveryLogEntry,
    AlertHistoryEntry,
    BotStats,
    AudioWatch,
    AudioWatch,
    ChatAuth,
    CollabAlert,
    DeletedSubscriptionCartItem,
    DonationAlertsAuth,
    DropsAuth,
    ChannelStatsSample,
    ChannelStatsTrack,
    StreamCategoryMark,
    VodProxyLink,
    MaxDestination,
    MaxLinkCode,
    MaxUser,
    FollowMonitor,
    FollowMonitorEvent,
    FollowMonitorFollower,
    GiveawaysPrefs,
    GiveawayCatalogEntry,
    giveaway_entries_from_json,
    giveaway_entries_to_json,
    PremiumChannel,
    PremiumGift,
    PremiumPromoCode,
    PremiumPurchase,
    ReferralCreditRef,
    ReferralStats,
    ReferralWithdrawal,
    ScheduledBroadcast,
    SteamSync,
    Subscription,
    TwitchSync,
    WatchFilter,
    WatchPrefs,
    WhisperAlert,
    _cart_item_from_row,
    _row_to_alert_delivery_log,
    _row_to_alert_history,
    _row_to_audio_watch,
    _row_to_chat_auth,
    _row_to_channel_stats_sample,
    _row_to_channel_stats_track,
    _row_to_stream_category_mark,
    _row_to_vod_proxy_link,
    _row_to_max_destination,
    _row_to_max_link_code,
    _row_to_max_user,
    _row_to_follow_monitor,
    _row_to_follow_monitor_event,
    _row_to_follow_monitor_follower,
    _row_to_referral_withdrawal,
    _row_to_steam_sync,
    _row_to_sub,
    _row_to_twitch_sync,
    _row_to_whisper_alert,
    _row_to_collab_alert,
    _scheduled_broadcast_from_row,
    _subscription_cart_snapshot,
    dump_watch_filters,
    parse_watch_filters,
    watch_filter_auto_name,
)

logger = logging.getLogger(__name__)

# Concurrent queries without one stuck PG wait holding a process-wide lock
# (that pattern froze Telegram handlers during IGDB merge / premium scans).
_DEFAULT_POOL_SIZE = 8
_POOL_ACQUIRE_TIMEOUT_SEC = 60.0
_SCHEMA_INIT_DEADLOCK_ATTEMPTS = 5

# Blue/green keeps the live color querying while a new process runs _init_schema.
# PostgreSQL still takes AccessExclusiveLock for ALTER ... IF NOT EXISTS even when
# the column is already present, which deadlocks with ordinary SELECTs.
_CREATE_TABLE_IF_NOT_EXISTS_RE = re.compile(
    r"^CREATE TABLE IF NOT EXISTS ([A-Za-z_][A-Za-z0-9_]*)\b",
    re.I,
)
_CREATE_INDEX_IF_NOT_EXISTS_RE = re.compile(
    r"^CREATE (?:UNIQUE )?INDEX IF NOT EXISTS ([A-Za-z_][A-Za-z0-9_]*)\b",
    re.I,
)
_ADD_COLUMN_RE = re.compile(
    r"^ALTER TABLE ([A-Za-z_][A-Za-z0-9_]*) ADD COLUMN (?:IF NOT EXISTS )?([A-Za-z_][A-Za-z0-9_]*)\b",
    re.I,
)
_SET_DEFAULT_RE = re.compile(
    r"^ALTER TABLE ([A-Za-z_][A-Za-z0-9_]*) ALTER COLUMN ([A-Za-z_][A-Za-z0-9_]*) SET DEFAULT (.+)$",
    re.I,
)
_DROP_TABLE_IF_EXISTS_RE = re.compile(
    r"^DROP TABLE IF EXISTS ([A-Za-z_][A-Za-z0-9_]*)\b",
    re.I,
)
_DROP_INDEX_IF_EXISTS_RE = re.compile(
    r"^DROP INDEX IF EXISTS ([A-Za-z_][A-Za-z0-9_]*)\b",
    re.I,
)


def _normalize_schema_sql(sql: str) -> str:
    return " ".join(str(sql).split())


def schema_ddl_catalog_probe(sql: str) -> tuple[str, tuple[str, ...]] | None:
    """Classify idempotent DDL that can be skipped after a catalog lookup.

    Returns ``(kind, keys)`` or ``None`` when the statement must run as-is.
    Kinds: table_exists, index_exists, column_exists, column_default,
    table_missing, index_missing.
    """
    text = _normalize_schema_sql(sql)
    match = _CREATE_TABLE_IF_NOT_EXISTS_RE.match(text)
    if match:
        return "table_exists", (match.group(1).lower(),)
    match = _CREATE_INDEX_IF_NOT_EXISTS_RE.match(text)
    if match:
        return "index_exists", (match.group(1).lower(),)
    match = _ADD_COLUMN_RE.match(text)
    if match:
        return "column_exists", (match.group(1).lower(), match.group(2).lower())
    match = _SET_DEFAULT_RE.match(text)
    if match:
        return "column_default", (
            match.group(1).lower(),
            match.group(2).lower(),
            match.group(3).strip(),
        )
    match = _DROP_TABLE_IF_EXISTS_RE.match(text)
    if match:
        return "table_missing", (match.group(1).lower(),)
    match = _DROP_INDEX_IF_EXISTS_RE.match(text)
    if match:
        return "index_missing", (match.group(1).lower(),)
    return None


def _normalize_pg_default(value: str | None) -> str:
    text = " ".join(str(value or "").split()).strip().lower()
    if "::" in text:
        text = text.split("::", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] == "'":
        text = text[1:-1]
    return text


def _is_pg_deadlock(exc: BaseException) -> bool:
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if sqlstate == "40P01":
        return True
    return "deadlock detected" in str(exc).lower()


class _SchemaCursor:
    """Skip no-op schema DDL so live traffic is not blocked on AccessExclusiveLock."""

    def __init__(self, db: "PostgresDatabase", cur: Any) -> None:
        self._db = db
        self._cur = cur

    def execute(self, sql: Any, params: Any = None) -> Any:
        if params is None and self._db._schema_ddl_already_applied(self._cur, str(sql)):
            return self
        if params is None:
            return self._cur.execute(sql)
        return self._cur.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)


def _normalize_pg_url(database_url: str) -> str:
    url = database_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.setdefault("sslmode", "require")
    return urlunparse(parsed._replace(query=urlencode(query)))


class PostgresDatabase:
    def __init__(self, database_url: str) -> None:
        import psycopg  # noqa: PLC0415

        self._psycopg = psycopg
        self._dsn = _normalize_pg_url(database_url)
        try:
            size = int(os.getenv("POSTGRES_POOL_SIZE", str(_DEFAULT_POOL_SIZE)) or _DEFAULT_POOL_SIZE)
        except ValueError:
            size = _DEFAULT_POOL_SIZE
        self._pool_size = max(2, min(32, size))
        self._pool: queue.Queue[Any] = queue.Queue(maxsize=self._pool_size)
        self._pool_created = 0
        self._pool_create_lock = threading.Lock()
        self._init_schema()
        self._migrate_thumbnail_placeholder()
        logger.info(
            "Database: PostgreSQL (DATABASE_URL) pool_size=%s", self._pool_size
        )

    def _new_connection(self) -> Any:
        return self._psycopg.connect(self._dsn, connect_timeout=30)

    def _acquire(self) -> Any:
        """Borrow a pooled connection; never blocks other borrowers on PG wait."""
        end = time.monotonic() + _POOL_ACQUIRE_TIMEOUT_SEC
        while True:
            try:
                conn = self._pool.get_nowait()
            except queue.Empty:
                conn = None
            if conn is not None:
                if getattr(conn, "closed", True):
                    with self._pool_create_lock:
                        self._pool_created = max(0, self._pool_created - 1)
                    continue
                return conn
            with self._pool_create_lock:
                if self._pool_created < self._pool_size:
                    self._pool_created += 1
                    try:
                        return self._new_connection()
                    except Exception:
                        self._pool_created -= 1
                        raise
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"PostgreSQL pool exhausted (size={self._pool_size})"
                )
            try:
                conn = self._pool.get(timeout=min(remaining, 5.0))
            except queue.Empty:
                continue
            if getattr(conn, "closed", True):
                with self._pool_create_lock:
                    self._pool_created = max(0, self._pool_created - 1)
                continue
            return conn

    def _release(self, conn: Any, *, discard: bool = False) -> None:
        if discard or getattr(conn, "closed", True):
            try:
                if conn is not None and not getattr(conn, "closed", True):
                    conn.close()
            except Exception:
                pass
            with self._pool_create_lock:
                self._pool_created = max(0, self._pool_created - 1)
            return
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass
            with self._pool_create_lock:
                self._pool_created = max(0, self._pool_created - 1)

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        conn = self._acquire()
        discard = False
        try:
            yield conn
            conn.commit()
        except Exception:
            discard = True
            try:
                if not getattr(conn, "closed", True):
                    conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._release(conn, discard=discard)

    @contextmanager
    def _bulk_conn(self) -> Iterator[Any]:
        # Dedicated connection outside the pool — long IGDB / follower rewrites
        # must not occupy a pool slot for minutes.
        conn = self._new_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def _cursor(self, conn: Any) -> Any:
        from psycopg.rows import dict_row  # noqa: PLC0415

        return conn.cursor(row_factory=dict_row)

    def _schema_ddl_already_applied(self, cur: Any, sql: str) -> bool:
        probe = schema_ddl_catalog_probe(sql)
        if probe is None:
            return False
        kind, keys = probe
        if kind == "table_exists":
            cur.execute(
                """
                SELECT 1
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind IN ('r', 'p')
                  AND c.relname = %s
                """,
                (keys[0],),
            )
            return cur.fetchone() is not None
        if kind == "index_exists":
            cur.execute(
                """
                SELECT 1
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind = 'i'
                  AND c.relname = %s
                """,
                (keys[0],),
            )
            return cur.fetchone() is not None
        if kind == "column_exists":
            cur.execute(
                """
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = %s
                  AND column_name = %s
                """,
                (keys[0], keys[1]),
            )
            return cur.fetchone() is not None
        if kind == "column_default":
            cur.execute(
                """
                SELECT column_default
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = %s
                  AND column_name = %s
                """,
                (keys[0], keys[1]),
            )
            row = cur.fetchone()
            if row is None:
                return False
            current = row["column_default"] if isinstance(row, dict) else row[0]
            return _normalize_pg_default(current) == _normalize_pg_default(keys[2])
        if kind == "table_missing":
            cur.execute(
                """
                SELECT 1
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind IN ('r', 'p')
                  AND c.relname = %s
                """,
                (keys[0],),
            )
            return cur.fetchone() is None
        if kind == "index_missing":
            cur.execute(
                """
                SELECT 1
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind = 'i'
                  AND c.relname = %s
                """,
                (keys[0],),
            )
            return cur.fetchone() is None
        return False

    def _init_schema(self) -> None:
        last_exc: BaseException | None = None
        for attempt in range(1, _SCHEMA_INIT_DEADLOCK_ATTEMPTS + 1):
            try:
                self._init_schema_once()
                return
            except Exception as exc:
                last_exc = exc
                if (
                    not _is_pg_deadlock(exc)
                    or attempt >= _SCHEMA_INIT_DEADLOCK_ATTEMPTS
                ):
                    raise
                logger.warning(
                    "PostgreSQL schema init deadlock, retry %s/%s",
                    attempt,
                    _SCHEMA_INIT_DEADLOCK_ATTEMPTS,
                )
                time.sleep(0.15 * attempt)
        if last_exc is not None:
            raise last_exc

    def _init_schema_once(self) -> None:
        with self._conn() as conn:
            cur = _SchemaCursor(self, self._cursor(conn))
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id SERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    twitch_username TEXT NOT NULL,
                    twitch_user_id TEXT NOT NULL,
                    message_template TEXT NOT NULL,
                    dest_type TEXT NOT NULL,
                    chat_id BIGINT NOT NULL,
                    thread_id BIGINT,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    delete_previous BOOLEAN NOT NULL DEFAULT FALSE,
                    disable_link_preview BOOLEAN NOT NULL DEFAULT FALSE,
                    disable_notification BOOLEAN NOT NULL DEFAULT FALSE,
                    delay_minutes INTEGER NOT NULL DEFAULT 0,
                    last_message_id BIGINT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_subs_twitch_user_id
                ON subscriptions(twitch_user_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_subs_owner_id
                ON subscriptions(owner_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    locale TEXT,
                    first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_usernames (
                    username TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_usernames_user
                ON user_usernames(user_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_display_names (
                    user_id BIGINT PRIMARY KEY,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_display_names_full
                ON user_display_names(full_name)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_publishers (
                    chat_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    granted_by BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (chat_id, user_id)
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_publishers_granted_by
                ON chat_publishers(granted_by)
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS disable_notification BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS manual_template BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS manual_alert_text TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS manual_alert_stream_id TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS end_stream_stats BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS end_edit_live_alert
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS delay_minutes INTEGER NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS suppress_repeat_minutes INTEGER NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_cooldown_until TIMESTAMPTZ
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_delete_fail BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS ignore_keywords TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS use_global_ignore BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS category_filter TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS image_file_id TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS image_position TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS from_twitch_sync BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS paused_for_reauth BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS from_watch_suggest BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS sync_user_edited BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS category_watch_prefs TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS category_watch_live_ids TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS category_watch_primed BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS schedule_reminder_minutes INTEGER NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS last_schedule_reminder_segment_id TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS schedule_reminder_configured
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                UPDATE subscriptions
                SET schedule_reminder_configured = TRUE
                WHERE schedule_reminder_minutes > 0
                  AND schedule_reminder_configured = FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_on_live BOOLEAN NOT NULL DEFAULT TRUE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_on_end BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_on_category_change
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_on_collab
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS collab_message_template
                TEXT NOT NULL DEFAULT ''
                """
            )
            # Separate collab template required; clear any prior flag-only enable.
            cur.execute(
                """
                UPDATE subscriptions
                SET notify_on_collab = FALSE
                WHERE notify_on_collab IS TRUE
                  AND TRIM(COALESCE(collab_message_template, '')) = ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS collab_edit_previous
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_on_drops
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS drops_game_id
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS release_watch_prefs
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS giveaway_watch_prefs
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS discord_webhook
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS webhook_url
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS webhook_secret
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS stream_platform
                TEXT NOT NULL DEFAULT 'twitch'
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS stream_url
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS delete_other_alerts
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS last_message_at TIMESTAMPTZ
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS last_companion_message_id BIGINT
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS is_demo BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS trial_paused BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS delivery_paused BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS wizard_draft BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS strip_name_mentions
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS attach_chat_button
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS attach_live_remind_button
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS notify_on_schedule_cancel
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS schedule_cancel_template
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS schedule_cancel_notified_days
                TEXT NOT NULL DEFAULT '[]'
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS custom_buttons
                TEXT NOT NULL DEFAULT '[]'
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS multistream_channels
                TEXT NOT NULL DEFAULT '[]'
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS button_style
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS pin_message
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS use_stream_defaults
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS repeat_notify_minutes
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS block_overlap
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS block_repeat_when_last
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS schedule_reminder_block_repeats
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS last_schedule_reminder_day TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS pinned_message_id BIGINT
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS delete_previous_after_minutes
                INTEGER NOT NULL DEFAULT 2820
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS pin_unpin_after_minutes
                INTEGER NOT NULL DEFAULT -1
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS pin_unpin_at TIMESTAMPTZ
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS top_donations
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS top_donations_template
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS donationalerts_auth (
                    owner_id BIGINT PRIMARY KEY,
                    da_user_id TEXT NOT NULL DEFAULT '',
                    da_code TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    access_token TEXT NOT NULL DEFAULT '',
                    access_expires_at BIGINT NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS receive_bot_updates BOOLEAN NOT NULL DEFAULT TRUE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS receive_availability_updates BOOLEAN NOT NULL DEFAULT TRUE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS receive_other_updates BOOLEAN NOT NULL DEFAULT TRUE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS receive_promo_updates BOOLEAN NOT NULL DEFAULT TRUE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS receive_sync_updates BOOLEAN NOT NULL DEFAULT TRUE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS receive_beta_updates BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS hide_streamer_telegram_all
                    BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS bot_blocked BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS bot_blocked_at BIGINT
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_users_bot_blocked_at
                ON users(bot_blocked_at)
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS welcome_demo_due_at BIGINT
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_users_welcome_demo_due_at
                ON users(welcome_demo_due_at)
                WHERE welcome_demo_due_at IS NOT NULL
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS last_interaction_at BIGINT
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_users_last_interaction_at
                ON users(last_interaction_at)
                """
            )
            cur.execute(
                """
                UPDATE users
                SET last_interaction_at = EXTRACT(EPOCH FROM first_seen)::BIGINT
                WHERE last_interaction_at IS NULL
                  AND first_seen IS NOT NULL
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS saved_schedule_hour INTEGER
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS saved_schedule_minute INTEGER
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS schedule_utc_offset_minutes INTEGER
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS vacation_auto_exit_at TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS vacation_ends_at TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS schedule_twitch_user_id TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS deferred_schedule_publish_json
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS deferred_schedule_at TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS watch_prefs TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS global_ignore_keywords TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS stream_alert_defaults TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS global_ignore_igdb TEXT NOT NULL DEFAULT '[]'
                """
            )
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'users'
                      AND column_name = 'premium_permanent'
                ) AS had_col
                """
            )
            had_premium = bool(cur.fetchone()["had_col"])
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_permanent BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            for col_sql in (
                "premium_stars_charge_id TEXT NOT NULL DEFAULT ''",
                "premium_stars_until BIGINT NOT NULL DEFAULT 0",
                "premium_stars_canceled BOOLEAN NOT NULL DEFAULT FALSE",
                "premium_twitch_user_id TEXT NOT NULL DEFAULT ''",
                "premium_twitch_refresh TEXT NOT NULL DEFAULT ''",
                "premium_twitch_active BOOLEAN NOT NULL DEFAULT FALSE",
                "premium_twitch_checked_at TIMESTAMPTZ",
                "premium_stars_paid_at TIMESTAMPTZ",
                "referred_by BIGINT",
                "start_arg TEXT NOT NULL DEFAULT ''",
                "premium_trial_until BIGINT NOT NULL DEFAULT 0",
                "premium_trial_used BOOLEAN NOT NULL DEFAULT FALSE",
                "premium_features TEXT NOT NULL DEFAULT ''",
                "premium_refund_surcharge TEXT NOT NULL DEFAULT ''",
                "premium_attr_source TEXT NOT NULL DEFAULT ''",
                "premium_attr_feature TEXT NOT NULL DEFAULT ''",
                "premium_attr_at BIGINT NOT NULL DEFAULT 0",
                "advanced_mode INTEGER",
                "message_draft INTEGER",
                # New installs: default on. Existing DBs already have the column
                # (false for legacy rows); default is flipped below.
                "topics_enabled BOOLEAN NOT NULL DEFAULT TRUE",
                "topics_intro_sent BOOLEAN NOT NULL DEFAULT TRUE",
                "notifications_paused_until BIGINT NOT NULL DEFAULT 0",
                "template_typo_notice_sent BOOLEAN NOT NULL DEFAULT FALSE",
                "premium_label_enabled BOOLEAN NOT NULL DEFAULT FALSE",
                # KnockAds: unix time of last successful ad send (at most 1/UTC day).
                "knockads_last_ad_at BIGINT NOT NULL DEFAULT 0",
            ):
                cur.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col_sql}")
            # Legacy rows keep topics_enabled=false; only the column default for
            # inserts that omit the flag (and fresh ADD COLUMN) becomes on.
            cur.execute(
                "ALTER TABLE users ALTER COLUMN topics_enabled SET DEFAULT TRUE"
            )
            cur.execute(
                "ALTER TABLE users ALTER COLUMN topics_intro_sent SET DEFAULT TRUE"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_topic_threads (
                    user_id BIGINT NOT NULL,
                    topic_key TEXT NOT NULL,
                    message_thread_id BIGINT NOT NULL,
                    PRIMARY KEY (user_id, topic_key)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dm_topic_user_messages (
                    chat_id BIGINT NOT NULL,
                    thread_id BIGINT NOT NULL,
                    message_id BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (chat_id, thread_id, message_id)
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_dm_topic_user_messages_created
                ON dm_topic_user_messages(created_at)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_streamer_topics (
                    user_id BIGINT NOT NULL,
                    twitch_user_id TEXT NOT NULL,
                    twitch_login TEXT NOT NULL DEFAULT '',
                    message_thread_id BIGINT,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    icon_emoji TEXT NOT NULL DEFAULT '',
                    icon_custom_emoji_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (user_id, twitch_user_id)
                )
                """
            )
            if not had_premium:
                cur.execute("UPDATE users SET premium_permanent = TRUE")
                cur.execute(
                    """
                    INSERT INTO users (user_id, premium_permanent)
                    SELECT DISTINCT s.owner_id, TRUE
                    FROM subscriptions s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM users u WHERE u.user_id = s.owner_id
                    )
                    ON CONFLICT (user_id) DO UPDATE SET premium_permanent = TRUE
                    """
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS referral_credits (
                    id SERIAL PRIMARY KEY,
                    referrer_id BIGINT NOT NULL,
                    invitee_id BIGINT NOT NULL,
                    charge_id TEXT NOT NULL UNIQUE,
                    stars_paid INTEGER NOT NULL,
                    commission_stars INTEGER NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS premium_purchases (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    charge_id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    stars INTEGER NOT NULL DEFAULT 0,
                    features TEXT NOT NULL DEFAULT '',
                    until_unix BIGINT NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT '',
                    source_feature TEXT NOT NULL DEFAULT '',
                    paid_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    digest_sent_at TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_premium_purchases_digest
                ON premium_purchases(digest_sent_at)
                """
            )
            cur.execute(
                """
                ALTER TABLE premium_purchases
                ADD COLUMN IF NOT EXISTS is_renewal BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE premium_purchases
                ADD COLUMN IF NOT EXISTS user_refund BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_referral_credits_referrer
                ON referral_credits(referrer_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS referral_withdrawals (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    amount INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    resolved_at TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_referral_withdrawals_user
                ON referral_withdrawals(user_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
                    id SERIAL PRIMARY KEY,
                    msg_type TEXT NOT NULL,
                    text TEXT NOT NULL,
                    scheduled_at TIMESTAMPTZ NOT NULL,
                    sent_at TIMESTAMPTZ,
                    created_by BIGINT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS knockads_creatives (
                    id SERIAL PRIMARY KEY,
                    fingerprint TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    payload TEXT NOT NULL,
                    created_at BIGINT NOT NULL,
                    notified_at BIGINT NOT NULL DEFAULT 0,
                    decided_at BIGINT NOT NULL DEFAULT 0,
                    decided_by BIGINT NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS premium_promo_codes (
                    code TEXT PRIMARY KEY,
                    discount_percent INTEGER NOT NULL,
                    valid_from BIGINT NOT NULL,
                    valid_until BIGINT NOT NULL,
                    excluded_kinds TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE premium_promo_codes
                ADD COLUMN IF NOT EXISTS excluded_kinds TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS premium_promo_redemptions (
                    code TEXT NOT NULL,
                    user_id BIGINT NOT NULL,
                    redeemed_at BIGINT NOT NULL,
                    charge_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (code, user_id)
                )
                """
            )
            cur.execute(
                """
                INSERT INTO premium_promo_codes
                    (code, discount_percent, valid_from, valid_until, excluded_kinds)
                VALUES ('halloween', 31, 1793464923, 1793551323, 'life,gift_life')
                ON CONFLICT (code) DO NOTHING
                """
            )
            cur.execute(
                """
                UPDATE premium_promo_codes
                SET excluded_kinds = 'life,gift_life'
                WHERE code = 'halloween'
                  AND COALESCE(excluded_kinds, '') = ''
                """
            )
            # 1111: 11% off, 24h from 2026-11-11 15:49 UTC; not for lifetime.
            cur.execute(
                """
                INSERT INTO premium_promo_codes
                    (code, discount_percent, valid_from, valid_until, excluded_kinds)
                VALUES ('1111', 11, 1794412181, 1794498581, 'life,gift_life')
                ON CONFLICT (code) DO NOTHING
                """
            )
            cur.execute(
                """
                ALTER TABLE scheduled_broadcasts
                ADD COLUMN IF NOT EXISTS recipient_ids TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE scheduled_broadcasts
                ADD COLUMN IF NOT EXISTS sent_utc_offsets TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE scheduled_broadcasts
                ADD COLUMN IF NOT EXISTS sent_count INTEGER NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE scheduled_broadcasts
                ADD COLUMN IF NOT EXISTS pin_message BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcast_deliveries (
                    broadcast_id INTEGER NOT NULL REFERENCES scheduled_broadcasts(id) ON DELETE CASCADE,
                    user_id BIGINT NOT NULL,
                    message_id BIGINT NOT NULL,
                    PRIMARY KEY (broadcast_id, user_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcast_feedback (
                    broadcast_id INTEGER NOT NULL REFERENCES scheduled_broadcasts(id) ON DELETE CASCADE,
                    user_id BIGINT NOT NULL,
                    vote SMALLINT NOT NULL CHECK (vote IN (1, -1)),
                    PRIMARY KEY (broadcast_id, user_id)
                )
                """
            )
            cur.execute("DROP TABLE IF EXISTS lucky_templates")
            # Legacy Render/Aiven status RSS dedupe — removed after VPS migration.
            cur.execute("DROP TABLE IF EXISTS render_status_seen")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS twitch_sync (
                    owner_id BIGINT PRIMARY KEY,
                    twitch_user_id TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    period_days INTEGER NOT NULL,
                    next_sync_at TIMESTAMPTZ NOT NULL,
                    last_sync_at TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE twitch_sync
                ADD COLUMN IF NOT EXISTS needs_reauth BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS steam_sync (
                    owner_id BIGINT PRIMARY KEY,
                    steam_id TEXT NOT NULL,
                    period_days INTEGER NOT NULL,
                    next_sync_at TIMESTAMPTZ NOT NULL,
                    last_sync_at TIMESTAMPTZ,
                    sync_giveaways BOOLEAN NOT NULL DEFAULT FALSE,
                    sync_releases BOOLEAN NOT NULL DEFAULT FALSE
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_twitch_needs_reauth
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS twitch_reauth_notified_at TIMESTAMPTZ
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_twitch_grace_until
                BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_stars_grace_until
                BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_stars_pay_reminded_until
                BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_feat_pay_reminded
                TEXT NOT NULL DEFAULT '{}'
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_trial_offer_sent
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_pay_started_at
                BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_pay_started_kind
                TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS premium_pay_abandon_reminded
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS engagement_nudge_day TEXT
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS wizard_draft_remind_due_at BIGINT
                """
            )
            cur.execute(
                """
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS wizard_draft_reminded
                BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_users_wizard_draft_remind_due_at
                ON users(wizard_draft_remind_due_at)
                WHERE wizard_draft_remind_due_at IS NOT NULL
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS whisper_alerts (
                    owner_id BIGINT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    eventsub_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE whisper_alerts
                ADD COLUMN IF NOT EXISTS paused_for_reauth BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_whisper_alerts_twitch_user
                ON whisper_alerts(twitch_user_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS collab_alerts (
                    owner_id BIGINT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    eventsub_id TEXT NOT NULL DEFAULT '',
                    paused_for_reauth BOOLEAN NOT NULL DEFAULT FALSE
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_collab_alerts_twitch_user
                ON collab_alerts(twitch_user_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS collab_guest_seen (
                    session_id TEXT NOT NULL,
                    guest_user_id TEXT NOT NULL,
                    seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (session_id, guest_user_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS follow_monitor (
                    owner_id BIGINT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    next_sync_at TIMESTAMPTZ,
                    last_sync_at TIMESTAMPTZ,
                    needs_reauth BOOLEAN NOT NULL DEFAULT FALSE,
                    baseline_done BOOLEAN NOT NULL DEFAULT FALSE,
                    notify_follow BOOLEAN NOT NULL DEFAULT FALSE,
                    notify_unfollow BOOLEAN NOT NULL DEFAULT FALSE,
                    notify_live BOOLEAN NOT NULL DEFAULT FALSE,
                    eventsub_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE follow_monitor
                ADD COLUMN IF NOT EXISTS notify_follow BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE follow_monitor
                ADD COLUMN IF NOT EXISTS notify_unfollow BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE follow_monitor
                ADD COLUMN IF NOT EXISTS notify_live BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE follow_monitor
                ADD COLUMN IF NOT EXISTS eventsub_id TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS follow_monitor_followers (
                    owner_id BIGINT NOT NULL,
                    twitch_user_id TEXT NOT NULL,
                    login TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    followed_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (owner_id, twitch_user_id)
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_follow_monitor_followers_login
                ON follow_monitor_followers(owner_id, lower(login))
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS follow_monitor_events (
                    id BIGSERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    event_type TEXT NOT NULL,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    login TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    detected_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_follow_monitor_events_owner
                ON follow_monitor_events(owner_id, event_type, detected_at DESC)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS channel_stats_track (
                    owner_id BIGINT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    linked_at TIMESTAMPTZ,
                    last_sample_at TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS channel_stats_samples (
                    id BIGSERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    sampled_at TIMESTAMPTZ NOT NULL,
                    viewer_count INTEGER NOT NULL DEFAULT 0,
                    game_id TEXT NOT NULL DEFAULT '',
                    game_name TEXT NOT NULL DEFAULT '',
                    stream_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_channel_stats_samples_owner
                ON channel_stats_samples(owner_id, sampled_at)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS stream_category_marks (
                    id BIGSERIAL PRIMARY KEY,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    login TEXT NOT NULL DEFAULT '',
                    stream_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT '',
                    game_id TEXT NOT NULL DEFAULT '',
                    game_name TEXT NOT NULL DEFAULT '',
                    prev_game_name TEXT NOT NULL DEFAULT '',
                    marked_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_stream_category_marks_stream
                ON stream_category_marks(stream_id, marked_at)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_stream_category_marks_marked
                ON stream_category_marks(marked_at)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS vod_proxy_links (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    vod_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    token TEXT NOT NULL DEFAULT '',
                    created_at BIGINT NOT NULL DEFAULT 0,
                    expires_at BIGINT NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_vod_proxy_links_user
                ON vod_proxy_links(user_id, expires_at)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS max_users (
                    max_user_id BIGINT PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    lang TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS max_destinations (
                    id BIGSERIAL PRIMARY KEY,
                    max_user_id BIGINT NOT NULL REFERENCES max_users(max_user_id),
                    kind TEXT NOT NULL DEFAULT 'dm',
                    chat_id BIGINT,
                    public_id TEXT NOT NULL UNIQUE,
                    webhook_secret TEXT NOT NULL DEFAULT '',
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_max_destinations_user
                ON max_destinations(max_user_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_max_destinations_chat
                ON max_destinations(chat_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS max_link_codes (
                    code TEXT PRIMARY KEY,
                    max_user_id BIGINT NOT NULL REFERENCES max_users(max_user_id),
                    dest_id BIGINT NOT NULL REFERENCES max_destinations(id),
                    expires_at TIMESTAMPTZ NOT NULL,
                    consumed_at TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS max_delivery_log (
                    delivery_id TEXT PRIMARY KEY,
                    dest_id BIGINT NOT NULL REFERENCES max_destinations(id),
                    received_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS max_official_channel (
                    singleton SMALLINT PRIMARY KEY CHECK (singleton = 1),
                    chat_id BIGINT NOT NULL,
                    link TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_auth (
                    owner_id BIGINT PRIMARY KEY,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS audio_watch (
                    owner_id BIGINT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    dest TEXT NOT NULL DEFAULT 'telegram',
                    pair_hash TEXT NOT NULL DEFAULT '',
                    pair_token TEXT NOT NULL DEFAULT '',
                    last_problem TEXT NOT NULL DEFAULT '',
                    last_seen_at BIGINT NOT NULL DEFAULT 0,
                    agent_status TEXT NOT NULL DEFAULT '',
                    alert_message_ids TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_audio_watch_pair_hash
                ON audio_watch(pair_hash) WHERE pair_hash <> ''
                """
            )
            cur.execute(
                """
                ALTER TABLE audio_watch
                ADD COLUMN IF NOT EXISTS alert_message_ids TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS drops_auth (
                    owner_id BIGINT PRIMARY KEY,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    digest_enabled BOOLEAN NOT NULL DEFAULT FALSE
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE drops_auth
                ADD COLUMN IF NOT EXISTS digest_enabled BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE drops_auth
                ADD COLUMN IF NOT EXISTS access_token TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE drops_auth
                ADD COLUMN IF NOT EXISTS access_expires_at BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS drop_campaign_seen (
                    owner_id BIGINT NOT NULL,
                    campaign_id TEXT NOT NULL,
                    subscription_id BIGINT NOT NULL,
                    first_seen_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (owner_id, campaign_id, subscription_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS drop_claim_seen (
                    owner_id BIGINT NOT NULL,
                    drop_id TEXT NOT NULL,
                    first_seen_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (owner_id, drop_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS drop_stream_seen (
                    owner_id BIGINT NOT NULL,
                    subscription_id BIGINT NOT NULL,
                    stream_id TEXT NOT NULL,
                    first_seen_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (owner_id, subscription_id, stream_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS giveaways_prefs (
                    owner_id BIGINT PRIMARY KEY,
                    stores_json TEXT NOT NULL DEFAULT '[]',
                    platforms_json TEXT NOT NULL DEFAULT '[]',
                    digest_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    first_digest_sent BOOLEAN NOT NULL DEFAULT FALSE,
                    last_digest_at BIGINT NOT NULL DEFAULT 0,
                    deal_cut_min INTEGER,
                    last_digest_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE giveaways_prefs
                ADD COLUMN IF NOT EXISTS deal_cut_min INTEGER
                """
            )
            cur.execute(
                """
                ALTER TABLE giveaways_prefs
                ADD COLUMN IF NOT EXISTS last_digest_json TEXT NOT NULL DEFAULT '[]'
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS giveaway_seen (
                    owner_id BIGINT NOT NULL,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    seen_at BIGINT NOT NULL,
                    PRIMARY KEY (owner_id, source, external_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS giveaways_catalog (
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    store_id TEXT NOT NULL DEFAULT '',
                    platforms_json TEXT NOT NULL DEFAULT '[]',
                    claim_url TEXT NOT NULL DEFAULT '',
                    start_at TEXT NOT NULL DEFAULT '',
                    end_at TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    igdb_id BIGINT,
                    name TEXT NOT NULL DEFAULT '',
                    year TEXT NOT NULL DEFAULT '',
                    publisher TEXT NOT NULL DEFAULT '',
                    developer TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    cover_url TEXT NOT NULL DEFAULT '',
                    refreshed_at BIGINT NOT NULL DEFAULT 0,
                    PRIMARY KEY (source, external_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_send_daily (
                    owner_id BIGINT NOT NULL,
                    day TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (owner_id, day)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_history (
                    id SERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    subscription_id BIGINT,
                    twitch_username TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    message_text TEXT NOT NULL DEFAULT '',
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    stream_id TEXT NOT NULL DEFAULT '',
                    vod_id TEXT NOT NULL DEFAULT '',
                    vod_offset_seconds INTEGER,
                    viewed BOOLEAN NOT NULL DEFAULT FALSE,
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_history
                ADD COLUMN IF NOT EXISTS message_text TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_history
                ADD COLUMN IF NOT EXISTS twitch_user_id TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_history
                ADD COLUMN IF NOT EXISTS stream_id TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_history
                ADD COLUMN IF NOT EXISTS vod_id TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_history
                ADD COLUMN IF NOT EXISTS vod_offset_seconds INTEGER
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_history
                ADD COLUMN IF NOT EXISTS viewed BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_alert_history_owner_sent
                ON alert_history(owner_id, sent_at DESC)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_delivery_log (
                    id SERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    subscription_id BIGINT,
                    dest_type TEXT NOT NULL,
                    chat_id BIGINT NOT NULL,
                    message_id BIGINT,
                    thread_id BIGINT,
                    twitch_username TEXT NOT NULL DEFAULT '',
                    alert_type TEXT NOT NULL DEFAULT 'live',
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    stream_id TEXT NOT NULL DEFAULT '',
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_subscription_log (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    prompt_text TEXT NOT NULL DEFAULT '',
                    outcome TEXT NOT NULL,
                    reject_reason TEXT,
                    alert_type TEXT NOT NULL DEFAULT '',
                    twitch_login TEXT NOT NULL DEFAULT '',
                    dest TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'groq',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ai_subscription_log_created
                ON ai_subscription_log(created_at DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ai_subscription_log_user_created
                ON ai_subscription_log(user_id, created_at DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_alert_delivery_log_sent
                ON alert_delivery_log(sent_at DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_alert_delivery_log_owner_sent
                ON alert_delivery_log(owner_id, sent_at DESC)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS deleted_subscriptions_cart (
                    id SERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    is_demo BOOLEAN NOT NULL DEFAULT FALSE,
                    deleted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    subscription_json TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_del_subs_cart_owner_demo_deleted
                ON deleted_subscriptions_cart(owner_id, is_demo, deleted_at DESC)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_beta_enrollments (
                    user_id BIGINT NOT NULL,
                    feature_id TEXT NOT NULL,
                    enrolled BOOLEAN NOT NULL DEFAULT TRUE,
                    opted_in_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    opted_out_at TIMESTAMPTZ,
                    PRIMARY KEY (user_id, feature_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS beta_feature_announcements (
                    feature_id TEXT PRIMARY KEY,
                    announced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )


            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_games (
                    id BIGINT PRIMARY KEY,
                    name TEXT NOT NULL,
                    version_parent BIGINT,
                    first_release_date BIGINT,
                    total_rating_count INTEGER NOT NULL DEFAULT 0,
                    genres TEXT NOT NULL DEFAULT '',
                    game_modes TEXT NOT NULL DEFAULT '',
                    cover_id BIGINT,
                    summary TEXT NOT NULL DEFAULT '',
                    slug TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'igdb_games'
                  AND column_name IN ('summary', 'slug')
                """
            )
            igdb_game_cols = {str(r["column_name"]) for r in cur.fetchall()}
            if "summary" not in igdb_game_cols:
                cur.execute(
                    "ALTER TABLE igdb_games ADD COLUMN summary TEXT NOT NULL DEFAULT ''"
                )
                # Force games dump re-import so summaries fill after schema bump.
                cur.execute("DELETE FROM igdb_dump_state WHERE endpoint = 'games'")
            if "slug" not in igdb_game_cols:
                cur.execute(
                    "ALTER TABLE igdb_games ADD COLUMN slug TEXT NOT NULL DEFAULT ''"
                )
                cur.execute("DELETE FROM igdb_dump_state WHERE endpoint = 'games'")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_games_name_lower ON igdb_games (LOWER(name))"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_games_release ON igdb_games(first_release_date)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_games_rating ON igdb_games(total_rating_count)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_companies (
                    id BIGINT PRIMARY KEY,
                    name TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_companies_name_lower ON igdb_companies (LOWER(name))"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_genres (
                    id BIGINT PRIMARY KEY,
                    name TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_genres_name_lower ON igdb_genres (LOWER(name))"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_game_modes (
                    id BIGINT PRIMARY KEY,
                    name TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_game_modes_name_lower ON igdb_game_modes (LOWER(name))"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_external_twitch (
                    twitch_uid TEXT PRIMARY KEY,
                    game_id BIGINT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_ext_twitch_game ON igdb_external_twitch(game_id)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_external_steam (
                    steam_uid TEXT PRIMARY KEY,
                    game_id BIGINT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_ext_steam_game ON igdb_external_steam(game_id)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_involved (
                    game_id BIGINT NOT NULL,
                    company_id BIGINT NOT NULL,
                    is_developer BOOLEAN NOT NULL DEFAULT FALSE,
                    is_publisher BOOLEAN NOT NULL DEFAULT FALSE
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_involved_game ON igdb_involved(game_id)"
            )
            # Dedupe before unique index (legacy rows may lack a PK).
            cur.execute(
                """
                DELETE FROM igdb_involved a
                USING igdb_involved b
                WHERE a.ctid < b.ctid
                  AND a.game_id = b.game_id
                  AND a.company_id = b.company_id
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_igdb_involved_uniq
                ON igdb_involved(game_id, company_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_covers (
                    id BIGINT PRIMARY KEY,
                    game_id BIGINT,
                    image_id TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_covers_game ON igdb_covers(game_id)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_artworks (
                    id BIGINT PRIMARY KEY,
                    game_id BIGINT,
                    image_id TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_artworks_game ON igdb_artworks(game_id)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_platforms (
                    id BIGINT PRIMARY KEY,
                    name TEXT NOT NULL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_platforms_name_lower ON igdb_platforms (LOWER(name))"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_release_dates (
                    id BIGINT PRIMARY KEY,
                    game_id BIGINT NOT NULL,
                    platform_id BIGINT NOT NULL DEFAULT 0,
                    date BIGINT NOT NULL,
                    human TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_release_dates_game ON igdb_release_dates(game_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_igdb_release_dates_date ON igdb_release_dates(date)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_dump_state (
                    endpoint TEXT PRIMARY KEY,
                    dump_updated_at BIGINT NOT NULL DEFAULT 0,
                    synced_at BIGINT NOT NULL DEFAULT 0,
                    row_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # DeepL cache for IGDB EN summaries → bot locales (not a partner dump).
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS igdb_summary_translations (
                    source_hash TEXT NOT NULL,
                    lang TEXT NOT NULL,
                    translated TEXT NOT NULL,
                    PRIMARY KEY (source_hash, lang)
                )
                """
            )
            # BotHub AI alert covers — one image per Twitch Helix category id.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_game_covers (
                    twitch_game_id TEXT PRIMARY KEY,
                    game_name TEXT NOT NULL DEFAULT '',
                    image_bytes BYTEA NOT NULL,
                    content_type TEXT NOT NULL DEFAULT 'image/jpeg',
                    model TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute("SELECT COUNT(*) AS n FROM igdb_external_steam")
            steam_n = cur.fetchone()
            if int((steam_n["n"] if steam_n else 0) or 0) <= 0:
                cur.execute(
                    "DELETE FROM igdb_dump_state WHERE endpoint = 'external_games'"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS stream_poll_snapshot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    payload TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule_day_snapshot (
                    twitch_user_id TEXT PRIMARY KEY,
                    days_json TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS premium_channels (
                    twitch_user_id TEXT PRIMARY KEY,
                    twitch_login TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    owner_telegram_id BIGINT NOT NULL,
                    charge_id TEXT NOT NULL DEFAULT '',
                    paid_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    until_unix BIGINT NOT NULL DEFAULT 0,
                    canceled BOOLEAN NOT NULL DEFAULT FALSE
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE premium_channels
                ADD COLUMN IF NOT EXISTS until_unix BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                ALTER TABLE premium_channels
                ADD COLUMN IF NOT EXISTS canceled BOOLEAN NOT NULL DEFAULT FALSE
                """
            )
            cur.execute(
                """
                ALTER TABLE premium_channels
                ADD COLUMN IF NOT EXISTS pay_reminded_until BIGINT NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_premium_channels_login
                ON premium_channels(twitch_login)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS streamer_telegram_links (
                    twitch_login TEXT NOT NULL,
                    url TEXT NOT NULL,
                    source TEXT NOT NULL,
                    chat_id BIGINT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (twitch_login, url, source)
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_streamer_telegram_links_login
                ON streamer_telegram_links(twitch_login)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS streamer_telegram_hidden (
                    user_id BIGINT NOT NULL,
                    twitch_login TEXT NOT NULL,
                    PRIMARY KEY (user_id, twitch_login)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_share_tokens (
                    token TEXT PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    source_sub_id BIGINT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT 'share',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE alert_share_tokens
                ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'share'
                """
            )
            cur.execute("DROP INDEX IF EXISTS idx_alert_share_tokens_sub")
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_share_tokens_sub_purpose
                ON alert_share_tokens(source_sub_id, purpose)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_alert_jobs (
                    job_name TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    sub_id BIGINT NOT NULL,
                    due_at TIMESTAMPTZ NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pending_alert_jobs_due
                ON pending_alert_jobs(due_at)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS manual_alert_requests (
                    id BIGSERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    sub_id BIGINT NOT NULL,
                    alert_type TEXT NOT NULL DEFAULT 'live',
                    is_test BOOLEAN NOT NULL DEFAULT FALSE,
                    event_key TEXT NOT NULL DEFAULT '',
                    stream_snapshot TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                ALTER TABLE manual_alert_requests
                ADD COLUMN IF NOT EXISTS event_key TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                ALTER TABLE manual_alert_requests
                ADD COLUMN IF NOT EXISTS stream_snapshot TEXT NOT NULL DEFAULT ''
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_manual_alert_requests_owner
                ON manual_alert_requests(owner_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_clips_jobs (
                    id BIGSERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    vod_id TEXT NOT NULL,
                    vod_title TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    peaks_json TEXT NOT NULL DEFAULT '',
                    clips_json TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    progress_pct INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ai_clips_jobs_status
                ON ai_clips_jobs(status, id)
                """
            )
            cur.execute(
                """
                ALTER TABLE ai_clips_jobs
                ADD COLUMN IF NOT EXISTS progress_pct INTEGER NOT NULL DEFAULT 0
                """
            )
            cur.execute(
                """
                UPDATE ai_clips_jobs
                SET status = 'failed', error = 'duplicate', updated_at = NOW()
                WHERE status IN ('queued', 'analyzing', 'creating')
                  AND id NOT IN (
                    SELECT MIN(id) FROM ai_clips_jobs
                    WHERE status IN ('queued', 'analyzing', 'creating')
                    GROUP BY owner_id, vod_id
                  )
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_clips_jobs_active_owner_vod
                ON ai_clips_jobs(owner_id, vod_id)
                WHERE status IN ('queued', 'analyzing', 'creating')
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_clips_auto (
                    owner_id BIGINT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    last_vod_id TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS clip_compilation_jobs (
                    id BIGSERIAL PRIMARY KEY,
                    owner_id BIGINT NOT NULL,
                    period TEXT NOT NULL,
                    status TEXT NOT NULL,
                    token TEXT NOT NULL DEFAULT '',
                    path TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    progress_pct INTEGER NOT NULL DEFAULT 0,
                    expires_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_clip_compilation_jobs_status
                ON clip_compilation_jobs(status, id)
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_clip_compilation_jobs_token
                ON clip_compilation_jobs(token)
                WHERE token <> ''
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS premium_gifts (
                    token TEXT PRIMARY KEY,
                    buyer_id BIGINT NOT NULL,
                    kind TEXT NOT NULL,
                    charge_id TEXT NOT NULL UNIQUE,
                    stars INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    image_file_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    recipient_id BIGINT NOT NULL DEFAULT 0,
                    until_unix BIGINT NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    redeemed_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_premium_gifts_charge
                ON premium_gifts(charge_id)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS unreachable_chats (
                    chat_id BIGINT PRIMARY KEY,
                    marked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_flags (
                    name TEXT PRIMARY KEY
                )
                """
            )
            cur.execute(
                "SELECT 1 FROM schema_flags WHERE name = 'digest_cd_minutes_v1'"
            )
            if cur.fetchone() is None:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET suppress_repeat_minutes = 60
                    WHERE suppress_repeat_minutes = 0
                      AND (
                        COALESCE(notify_on_drops, FALSE) = TRUE
                        OR COALESCE(category_watch_prefs, '') != ''
                      )
                    """
                )
                cur.execute(
                    "INSERT INTO schema_flags(name) VALUES ('digest_cd_minutes_v1')"
                )
            # One-shot: delete-fail notice is always on when delete_previous is enabled.
            cur.execute(
                "SELECT 1 FROM schema_flags WHERE name = 'notify_delete_fail_always_v1'"
            )
            if cur.fetchone() is None:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET notify_delete_fail = TRUE
                    WHERE delete_previous = TRUE AND notify_delete_fail = FALSE
                    """
                )
                cur.execute(
                    "INSERT INTO schema_flags(name) VALUES ('notify_delete_fail_always_v1')"
                )

    def add_subscription(
        self,
        owner_id: int,
        twitch_username: str,
        twitch_user_id: str,
        message_template: str,
        dest_type: str,
        chat_id: int,
        thread_id: int | None,
        delete_previous: bool = False,
        notify_delete_fail: bool = False,
        disable_link_preview: bool = False,
        disable_notification: bool = False,
        manual_template: bool = False,
        end_stream_stats: bool = False,
        end_edit_live_alert: bool = False,
        strip_name_mentions: bool = False,
        attach_chat_button: bool = False,
        attach_live_remind_button: bool = False,
        custom_buttons: str = "[]",
        multistream_channels: str = "[]",
        button_style: str = "",
        delay_minutes: int = 0,
        suppress_repeat_minutes: int = 0,
        repeat_notify_minutes: str = "",
        block_overlap: bool = False,
        block_repeat_when_last: bool = False,
        schedule_reminder_minutes: int = 0,
        schedule_reminder_configured: bool = False,
        schedule_reminder_block_repeats: bool = False,
        ignore_keywords: str = "",
        use_global_ignore: bool = False,
        category_filter: str = "",
        image_file_id: str | None = None,
        image_position: str = "",
        enabled: bool = True,
        from_twitch_sync: bool = False,
        from_watch_suggest: bool = False,
        category_watch_prefs: str = "",
        release_watch_prefs: str = "",
        giveaway_watch_prefs: str = "",
        notify_on_live: bool = True,
        notify_on_end: bool = False,
        notify_on_category_change: bool = False,
        notify_on_collab: bool = False,
        collab_message_template: str = "",
        collab_edit_previous: bool = False,
        notify_on_drops: bool = False,
        drops_game_id: str = "",
        delete_other_alerts: bool = False,
        pin_message: bool = False,
        delete_previous_after_minutes: int = 2820,
        pin_unpin_after_minutes: int = -1,
        top_donations: bool = False,
        top_donations_template: str = "",
        is_demo: bool = False,
        notify_on_schedule_cancel: bool = False,
        schedule_cancel_template: str = "",
        use_stream_defaults: bool = False,
        discord_webhook: str = "",
        webhook_url: str = "",
        webhook_secret: str = "",
        stream_platform: str = "twitch",
        stream_url: str = "",
        wizard_draft: bool = False,
    ) -> int:
        from token_crypto import ensure_encrypted

        def _enc(raw: str) -> str:
            return ensure_encrypted(str(raw or "").strip())

        webhook_store = ""
        outbound_url_store = ""
        outbound_secret_store = ""
        if dest_type == "discord":
            webhook_store = _enc(discord_webhook)
            chat_id = 0
            thread_id = None
            pin_message = False
        elif dest_type == "webhook":
            outbound_url_store = _enc(webhook_url)
            outbound_secret_store = _enc(webhook_secret)
            chat_id = 0
            thread_id = None
            pin_message = False
            delete_previous = False
            notify_delete_fail = False
        elif dest_type == "max":
            # webhook_url column holds max_destinations.public_id (not a secret).
            outbound_url_store = str(webhook_url or "").strip()
            pin_message = False
            delete_previous = False
            notify_delete_fail = False
        elif dest_type == "vk":
            # chat_id = VK community id; webhook_secret = encrypted wall token.
            outbound_secret_store = _enc(webhook_secret)
            pin_message = False
            delete_previous = False
            notify_delete_fail = False
        plat = (stream_platform or "twitch").strip().lower() or "twitch"
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO subscriptions (
owner_id, twitch_username, twitch_user_id,
                    message_template, dest_type, chat_id, thread_id,
                    delete_previous, notify_delete_fail, disable_link_preview,
                    strip_name_mentions, attach_chat_button, attach_live_remind_button,
                    custom_buttons, multistream_channels, button_style,
                    delay_minutes, suppress_repeat_minutes, repeat_notify_minutes,
                    block_overlap, block_repeat_when_last, schedule_reminder_minutes,
                    schedule_reminder_configured, schedule_reminder_block_repeats,
                    ignore_keywords, use_global_ignore,
                    category_filter,
                    image_file_id, image_position, enabled, from_twitch_sync,
                    from_watch_suggest, category_watch_prefs, release_watch_prefs, giveaway_watch_prefs,
                    notify_on_live, notify_on_end, notify_on_category_change,
                    notify_on_drops, drops_game_id,
                    delete_other_alerts, pin_message,
                    top_donations, top_donations_template, is_demo,
                    notify_on_schedule_cancel, schedule_cancel_template,
                    use_stream_defaults, discord_webhook, webhook_url, webhook_secret,
                    stream_platform, stream_url, disable_notification, manual_template,
                    wizard_draft
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    owner_id,
                    (
                        twitch_username.lower()
                        if plat in ("twitch", "twitch_team")
                        else twitch_username
                    ),
                    twitch_user_id,
                    message_template,
                    dest_type,
                    chat_id,
                    thread_id,
                    delete_previous,
                    notify_delete_fail,
                    disable_link_preview,
                    bool(strip_name_mentions),
                    bool(attach_chat_button),
                    bool(attach_live_remind_button),
                    custom_buttons if str(custom_buttons or "").strip() else "[]",
                    (
                        multistream_channels
                        if str(multistream_channels or "").strip()
                        else "[]"
                    ),
                    (
                        str(button_style or "").strip().lower()
                        if str(button_style or "").strip().lower()
                        in ("primary", "success", "danger")
                        else ""
                    ),
                    max(0, int(delay_minutes)),
                    max(0, int(suppress_repeat_minutes)),
                    str(repeat_notify_minutes or ""),
                    bool(block_overlap),
                    bool(block_repeat_when_last),
                    max(0, int(schedule_reminder_minutes)),
                    bool(schedule_reminder_configured) or int(schedule_reminder_minutes) > 0,
                    bool(schedule_reminder_block_repeats),
                    ignore_keywords,
                    bool(use_global_ignore),
                    str(category_filter or ""),
                    image_file_id or None,
                    (image_position or "") if image_file_id else "",
                    enabled,
                    from_twitch_sync,
                    bool(from_watch_suggest),
                    str(category_watch_prefs or ""),
                    str(release_watch_prefs or ""),
                    str(giveaway_watch_prefs or ""),
                    bool(notify_on_live),
                    bool(notify_on_end),
                    bool(notify_on_category_change),
                    bool(notify_on_drops),
                    str(drops_game_id or ""),
                    bool(delete_other_alerts),
                    bool(pin_message),
                    bool(top_donations),
                    str(top_donations_template or ""),
                    bool(is_demo),
                    bool(notify_on_schedule_cancel),
                    str(schedule_cancel_template or ""),
                    bool(use_stream_defaults),
                    webhook_store,
                    outbound_url_store,
                    outbound_secret_store,
                    plat,
                    str(stream_url or "").strip(),
                    bool(disable_notification)
                    and dest_type not in ("discord", "webhook", "max", "vk"),
                    bool(manual_template),
                    bool(wizard_draft),
                ),
            )
            row = cur.fetchone()
            sub_id = int(row["id"])
            cur.execute(
                """
                UPDATE subscriptions
                SET notify_on_collab = %s,
                    collab_message_template = %s,
                    collab_edit_previous = %s
                WHERE id = %s
                """,
                (
                    bool(notify_on_collab),
                    str(collab_message_template or ""),
                    bool(collab_edit_previous) and bool(notify_on_collab),
                    sub_id,
                ),
            )
            cur.execute(
                """
                UPDATE subscriptions
                SET end_stream_stats = %s
                WHERE id = %s
                """,
                (bool(end_stream_stats), sub_id),
            )
            cur.execute(
                """
                UPDATE subscriptions
                SET end_edit_live_alert = %s
                WHERE id = %s
                """,
                (bool(end_edit_live_alert) and bool(notify_on_end), sub_id),
            )
            cur.execute(
                """
                UPDATE subscriptions
                SET delete_previous_after_minutes = %s,
                    pin_unpin_after_minutes = %s
                WHERE id = %s
                """,
                (
                    max(0, int(delete_previous_after_minutes)),
                    max(-1, int(pin_unpin_after_minutes)),
                    sub_id,
                ),
            )
        self.clear_welcome_demo_due_at(owner_id)
        return sub_id

    def _migrate_thumbnail_placeholder(self) -> None:
        tokens = ("{thumbnail_url}", "{thumb}", "{thumbnail}", "{preview}")
        try:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "SELECT id, message_template, schedule_cancel_template, "
                    "top_donations_template, image_file_id FROM subscriptions"
                )
                rows = cur.fetchall()
                for row in rows:
                    values = [
                        row.get("message_template") or "",
                        row.get("schedule_cancel_template") or "",
                        row.get("top_donations_template") or "",
                    ]
                    affected = any(
                        any(tok in (v or "") for tok in tokens) for v in values
                    )
                    if not affected:
                        continue
                    new_values = []
                    for v in values:
                        text = v or ""
                        for tok in tokens:
                            text = text.replace(tok, "")
                        new_values.append(text)
                    img = row.get("image_file_id")
                    new_img = img if img else "__stream_preview__"
                    cur.execute(
                        "UPDATE subscriptions SET message_template=%s, "
                        "schedule_cancel_template=%s, top_donations_template=%s, "
                        "image_file_id=%s WHERE id=%s",
                        (
                            new_values[0],
                            new_values[1],
                            new_values[2],
                            new_img,
                            row["id"],
                        ),
                    )
                conn.commit()
        except Exception:
            pass

    def get_subscription_by_id(self, sub_id: int) -> Subscription | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM subscriptions WHERE id = %s",
                (sub_id,),
            )
            row = cur.fetchone()
        return _row_to_sub(row) if row else None

    def set_last_message_id(
        self,
        sub_id: int,
        message_id: int | None,
        *,
        companion_message_id: int | None = None,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if message_id is None:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET last_message_id = NULL,
                        last_companion_message_id = NULL,
                        last_message_at = NULL
                    WHERE id = %s
                    """,
                    (sub_id,),
                )
            else:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET last_message_id = %s,
                        last_companion_message_id = %s,
                        last_message_at = NOW()
                    WHERE id = %s
                    """,
                    (message_id, companion_message_id, sub_id),
                )

    def set_pinned_message_id(self, sub_id: int, message_id: int | None) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET pinned_message_id = %s,
                    pin_unpin_at = NULL
                WHERE id = %s
                """,
                (message_id, sub_id),
            )

    def set_pin_unpin_at(self, sub_id: int, value: datetime | str | None) -> None:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                value = None
        elif value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE subscriptions SET pin_unpin_at = %s WHERE id = %s",
                (value, sub_id),
            )

    def get_subs_due_pin_unpin(self, now: datetime) -> list[Subscription]:
        cutoff = now.astimezone(timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE pinned_message_id IS NOT NULL
                  AND pin_unpin_at IS NOT NULL
                  AND pin_unpin_at <= %s
                ORDER BY id
                """,
                (cutoff,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_subs_previous_message_purge_candidates(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(delete_previous, FALSE)
                  AND last_message_id IS NOT NULL
                  AND dest_type NOT IN ('dm', 'discord', 'webhook', 'max', 'vk')
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def set_notify_cooldown(self, sub_id: int, minutes: int) -> None:
        if minutes <= 0:
            return
        until = datetime.now(timezone.utc).timestamp() + minutes * 60
        until_iso = datetime.fromtimestamp(until, tz=timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE subscriptions SET notify_cooldown_until = %s WHERE id = %s",
                (until_iso, sub_id),
            )

    def clear_notify_cooldown(self, sub_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE subscriptions SET notify_cooldown_until = NULL WHERE id = %s",
                (sub_id,),
            )

    def set_last_schedule_reminder_segment(
        self, sub_id: int, segment_id: str, *, day: str | None = None
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if day is None:
                cur.execute(
                    "UPDATE subscriptions SET last_schedule_reminder_segment_id = %s WHERE id = %s",
                    (segment_id, sub_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET last_schedule_reminder_segment_id = %s,
                        last_schedule_reminder_day = %s
                    WHERE id = %s
                    """,
                    (segment_id, str(day or "").strip() or None, sub_id),
                )

    def get_subscriptions_by_owner(self, owner_id: int) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM subscriptions WHERE owner_id = %s ORDER BY id",
                (owner_id,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_subscription(self, sub_id: int, owner_id: int) -> Subscription | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM subscriptions WHERE id = %s AND owner_id = %s",
                (sub_id, owner_id),
            )
            row = cur.fetchone()
        return _row_to_sub(row) if row else None

    def list_subscriptions_with_chat_button(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM subscriptions WHERE attach_chat_button IS TRUE ORDER BY id"
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def disable_all_chat_buttons(self) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET attach_chat_button = FALSE
                WHERE attach_chat_button IS TRUE
                """
            )
            return int(cur.rowcount or 0)

    def toggle_subscription(self, sub_id: int, owner_id: int) -> bool | None:
        sub = self.get_subscription(sub_id, owner_id)
        if not sub:
            return None
        new_state = not sub.enabled
        with self._conn() as conn:
            cur = self._cursor(conn)
            if new_state:
                cur.execute(
                    """
                    UPDATE subscriptions
                    SET enabled = TRUE, delivery_paused = FALSE
                    WHERE id = %s AND owner_id = %s
                    """,
                    (sub_id, owner_id),
                )
            else:
                cur.execute(
                    "UPDATE subscriptions SET enabled = FALSE WHERE id = %s AND owner_id = %s",
                    (sub_id, owner_id),
                )
        return new_state

    def enable_all_subscriptions(
        self, owner_id: int, *, demo: bool = False, max_count: int | None = None
    ) -> int:
        sub = """
            SELECT id FROM subscriptions
            WHERE owner_id = %s AND enabled = FALSE AND is_demo = %s
              AND trial_paused = FALSE
              AND COALESCE(delivery_paused, FALSE) = FALSE
            ORDER BY id
        """
        params: list[object] = [owner_id, bool(demo)]
        if max_count is not None:
            sub += " LIMIT %s"
            params.append(max(0, int(max_count)))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"UPDATE subscriptions SET enabled = TRUE WHERE id IN ({sub})",
                params,
            )
            return int(cur.rowcount)

    def delete_subscription(self, sub_id: int, owner_id: int, *, to_cart: bool = True) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            row = cur.execute(
                "SELECT * FROM subscriptions WHERE id = %s AND owner_id = %s",
                (sub_id, owner_id),
            ).fetchone()
            if not row:
                return False
            sub = _row_to_sub(row)
            if to_cart:
                payload = _subscription_cart_snapshot(sub)
                deleted_at = datetime.now(timezone.utc)
                cur.execute(
                    """
                    INSERT INTO deleted_subscriptions_cart (
                        owner_id, is_demo, deleted_at, subscription_json
                    ) VALUES (%s, %s, %s, %s)
                    """,
                    (
                        owner_id,
                        bool(sub.is_demo),
                        deleted_at,
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )
            cur.execute(
                "DELETE FROM subscriptions WHERE id = %s AND owner_id = %s",
                (sub_id, owner_id),
            )
            deleted = cur.rowcount > 0
        return deleted

    def list_deleted_subscriptions(
        self,
        owner_id: int,
        *,
        days: int,
        is_demo: bool,
        limit: int = 100,
    ) -> list[DeletedSubscriptionCartItem]:
        days = max(1, int(days))
        limit = max(1, int(limit))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        max_cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        effective_cutoff = max(cutoff, max_cutoff)

        with self._conn() as conn:
            cur = self._cursor(conn)
            rows = cur.execute(
                """
                SELECT id, deleted_at, subscription_json
                FROM deleted_subscriptions_cart
                WHERE owner_id = %s
                  AND is_demo = %s
                  AND deleted_at >= %s
                ORDER BY deleted_at DESC
                LIMIT %s
                """,
                (owner_id, bool(is_demo), effective_cutoff, int(limit)),
            ).fetchall()

        return [
            _cart_item_from_row(int(r["id"]), r.get("deleted_at"), r.get("subscription_json"))
            for r in rows
        ]

    def restore_deleted_subscriptions(
        self,
        owner_id: int,
        cart_ids: list[int],
        *,
        days: int,
        is_demo: bool,
        max_enabled: int | None = None,
    ) -> tuple[int, int]:
        if not cart_ids:
            return 0, 0
        days = max(1, int(days))
        cart_ids = [int(i) for i in cart_ids if str(i)]
        if not cart_ids:
            return 0, 0

        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        max_cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        effective_cutoff = max(cutoff, max_cutoff)

        with self._conn() as conn:
            cur = self._cursor(conn)
            placeholders = ",".join(["%s" for _ in cart_ids])
            rows = cur.execute(
                f"""
                SELECT id, subscription_json
                FROM deleted_subscriptions_cart
                WHERE owner_id = %s
                  AND is_demo = %s
                  AND id IN ({placeholders})
                  AND deleted_at >= %s
                """,
                (owner_id, bool(is_demo), *cart_ids, effective_cutoff),
            ).fetchall()

        restored_ids: list[int] = []
        enabled_restored = 0
        slots_used = 0
        for r in rows:
            try:
                payload = json.loads(r.get("subscription_json") or "{}")
            except Exception:
                continue
            from premium import alert_type_entitled_sync, is_promo_channel
            from types import SimpleNamespace

            login = str(payload.get("twitch_username") or "")
            promo = is_promo_channel(login, self)
            type_ok = alert_type_entitled_sync(
                self,
                owner_id,
                SimpleNamespace(
                    notify_on_live=bool(payload.get("notify_on_live", True)),
                    notify_on_end=bool(payload.get("notify_on_end")),
                    notify_on_category_change=bool(
                        payload.get("notify_on_category_change")
                    ),
                    notify_on_drops=bool(payload.get("notify_on_drops")),
                    schedule_reminder_configured=bool(
                        payload.get("schedule_reminder_configured")
                    ),
                    release_watch_prefs=str(payload.get("release_watch_prefs") or ""),
                    giveaway_watch_prefs=str(
                        payload.get("giveaway_watch_prefs") or ""
                    ),
                    twitch_username=login,
                ),
            )
            if not type_ok:
                sub_enabled = False
            elif promo:
                sub_enabled = True
            elif max_enabled is not None:
                sub_enabled = slots_used < max(0, int(max_enabled))
            else:
                sub_enabled = True
            payload["enabled"] = sub_enabled
            if sub_enabled:
                enabled_restored += 1
                if not promo:
                    slots_used += 1
            # Drop keys add_subscription does not accept.
            payload.pop("sync_user_edited", None)
            payload.pop("category_watch_live_ids", None)
            payload.pop("category_watch_primed", None)
            self.add_subscription(owner_id=owner_id, **{
                k: payload[k]
                for k in (
                    "twitch_username",
                    "twitch_user_id",
                    "message_template",
                    "dest_type",
                    "chat_id",
                    "thread_id",
                    "delete_previous",
                    "notify_delete_fail",
                    "disable_link_preview",
                    "disable_notification",
                    "manual_template",
                    "end_stream_stats",
                    "end_edit_live_alert",
                    "strip_name_mentions",
                    "attach_chat_button",
                    "attach_live_remind_button",
                    "custom_buttons",
                    "multistream_channels",
                    "button_style",
                    "delay_minutes",
                    "suppress_repeat_minutes",
                    "repeat_notify_minutes",
                    "block_overlap",
                    "block_repeat_when_last",
                    "schedule_reminder_minutes",
                    "schedule_reminder_configured",
                    "schedule_reminder_block_repeats",
                    "ignore_keywords",
                    "use_global_ignore",
                    "category_filter",
                    "image_file_id",
                    "image_position",
                    "enabled",
                    "from_twitch_sync",
                    "from_watch_suggest",
                    "category_watch_prefs",
                    "release_watch_prefs",
                    "giveaway_watch_prefs",
                    "notify_on_live",
                    "notify_on_end",
                    "notify_on_category_change",
                    "notify_on_collab",
                    "collab_message_template",
                    "collab_edit_previous",
                    "notify_on_drops",
                    "drops_game_id",
                    "delete_other_alerts",
                    "pin_message",
                    "delete_previous_after_minutes",
                    "pin_unpin_after_minutes",
                    "top_donations",
                    "top_donations_template",
                    "is_demo",
                    "notify_on_schedule_cancel",
                    "schedule_cancel_template",
                    "use_stream_defaults",
                    "discord_webhook",
                    "webhook_url",
                    "webhook_secret",
                )
                if k in payload
            })
            restored_ids.append(int(r["id"]))

        if not restored_ids:
            return 0, 0
        with self._conn() as conn:
            cur = self._cursor(conn)
            del_placeholders = ",".join(["%s" for _ in restored_ids])
            cur.execute(
                f"""
                DELETE FROM deleted_subscriptions_cart
                WHERE owner_id = %s
                  AND is_demo = %s
                  AND id IN ({del_placeholders})
                """,
                (owner_id, bool(is_demo), *restored_ids),
            )

        return len(restored_ids), enabled_restored

    def discard_deleted_subscriptions(
        self,
        owner_id: int,
        cart_ids: list[int],
        *,
        is_demo: bool,
    ) -> int:
        cart_ids = [int(i) for i in cart_ids if str(i)]
        if not cart_ids:
            return 0
        with self._conn() as conn:
            cur = self._cursor(conn)
            placeholders = ",".join(["%s" for _ in cart_ids])
            cur.execute(
                f"""
                DELETE FROM deleted_subscriptions_cart
                WHERE owner_id = %s
                  AND is_demo = %s
                  AND id IN ({placeholders})
                """,
                (owner_id, bool(is_demo), *cart_ids),
            )
            return int(cur.rowcount or 0)

    def update_subscription(self, sub_id: int, owner_id: int, **fields: object) -> bool:
        mark_sync_edited = bool(fields.pop("mark_sync_edited", True))
        allowed = {
            "message_template",
            "dest_type",
            "chat_id",
            "thread_id",
            "delete_previous",
            "notify_delete_fail",
            "disable_link_preview",
            "disable_notification",
            "manual_template",
            "end_stream_stats",
            "end_edit_live_alert",
            "strip_name_mentions",
            "attach_chat_button",
            "attach_live_remind_button",
            "custom_buttons",
            "multistream_channels",
            "button_style",
            "delay_minutes",
            "suppress_repeat_minutes",
            "repeat_notify_minutes",
            "block_overlap",
            "block_repeat_when_last",
            "schedule_reminder_minutes",
            "schedule_reminder_configured",
            "schedule_reminder_block_repeats",
            "notify_on_live",
            "notify_on_end",
            "notify_on_category_change",
            "notify_on_collab",
            "collab_message_template",
            "collab_edit_previous",
            "notify_on_drops",
            "drops_game_id",
            "delete_other_alerts",
            "pin_message",
            "delete_previous_after_minutes",
            "pin_unpin_after_minutes",
            "pin_unpin_at",
            "top_donations",
            "top_donations_template",
            "ignore_keywords",
            "use_global_ignore",
            "category_filter",
            "image_file_id",
            "image_position",
            "twitch_username",
            "twitch_user_id",
            "category_watch_prefs",
            "release_watch_prefs",
            "giveaway_watch_prefs",
            "notify_on_schedule_cancel",
            "schedule_cancel_template",
            "schedule_cancel_notified_days",
            "use_stream_defaults",
            "discord_webhook",
            "webhook_url",
            "webhook_secret",
            "stream_platform",
            "stream_url",
            "wizard_draft",
        }
        updates: list[str] = []
        values: list[object] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key} = %s")
            if key in (
                "wizard_draft",
                "delete_previous",
                "notify_delete_fail",
                "disable_link_preview",
                "disable_notification",
                "manual_template",
                "end_stream_stats",
                "end_edit_live_alert",
                "strip_name_mentions",
                "attach_chat_button",
                "attach_live_remind_button",
                "schedule_reminder_configured",
                "notify_on_live",
                "notify_on_end",
                "notify_on_category_change",
                "notify_on_collab",
                "collab_edit_previous",
                "notify_on_drops",
                "delete_other_alerts",
                "pin_message",
                "top_donations",
                "use_global_ignore",
                "notify_on_schedule_cancel",
                "use_stream_defaults",
                "block_overlap",
                "block_repeat_when_last",
                "schedule_reminder_block_repeats",
            ):
                values.append(bool(value))
            elif key in (
                "delay_minutes",
                "suppress_repeat_minutes",
                "schedule_reminder_minutes",
            ):
                values.append(max(0, int(value)))
            elif key == "delete_previous_after_minutes":
                values.append(max(0, int(value)))
            elif key == "pin_unpin_after_minutes":
                values.append(max(-1, int(value)))
            elif key in ("discord_webhook", "webhook_url", "webhook_secret"):
                from token_crypto import ensure_encrypted

                values.append(ensure_encrypted(str(value or "").strip()))
            elif key in (
                "ignore_keywords",
                "repeat_notify_minutes",
                "category_filter",
                "drops_game_id",
                "twitch_username",
                "twitch_user_id",
                "category_watch_prefs",
                "release_watch_prefs",
                "giveaway_watch_prefs",
                "custom_buttons",
                "multistream_channels",
                "button_style",
                "schedule_cancel_template",
                "schedule_cancel_notified_days",
                "top_donations_template",
                "collab_message_template",
                "stream_platform",
                "stream_url",
            ):
                if key == "button_style":
                    from custom_buttons import normalize_button_style

                    values.append(normalize_button_style(str(value or "")))
                elif key == "stream_platform":
                    values.append(
                        (str(value or "twitch").strip().lower() or "twitch")
                    )
                else:
                    values.append(str(value or ""))
            elif key == "image_file_id":
                values.append(str(value) if value else None)
            elif key == "image_position":
                values.append(str(value or ""))
            else:
                values.append(value)
        if not updates:
            return self.get_subscription(sub_id, owner_id) is not None
        values.extend([sub_id, owner_id])
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"UPDATE subscriptions SET {', '.join(updates)} "
                "WHERE id = %s AND owner_id = %s",
                values,
            )
            updated = cur.rowcount > 0
            if updated and mark_sync_edited:
                cur.execute(
                    """
                    UPDATE subscriptions SET sync_user_edited = TRUE
                    WHERE id = %s AND owner_id = %s AND from_twitch_sync = TRUE
                    """,
                    (sub_id, owner_id),
                )
        return updated

    def get_user_locale(self, user_id: int) -> str | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("SELECT locale FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
        if not row or not row["locale"]:
            return None
        return str(row["locale"])

    def get_user_locales(self, user_ids: list[int]) -> dict[int, str | None]:
        if not user_ids:
            return {}
        unique = list(dict.fromkeys(int(uid) for uid in user_ids))
        out: dict[int, str | None] = {uid: None for uid in unique}
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT user_id, locale FROM users WHERE user_id = ANY(%s)",
                (unique,),
            )
            rows = cur.fetchall()
        for row in rows:
            loc = row["locale"]
            out[int(row["user_id"])] = str(loc) if loc else None
        return out

    def set_user_locale(self, user_id: int, locale: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    locale = %s
                WHERE user_id = %s
                """,
                (locale, user_id),
            )

    def get_user_start_arg(self, user_id: int) -> str:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT start_arg FROM users WHERE user_id = %s", (user_id,)
            )
            row = cur.fetchone()
        if not row or not row["start_arg"]:
            return ""
        return str(row["start_arg"])

    def set_user_start_arg(self, user_id: int, start_arg: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    start_arg = %s
                WHERE user_id = %s
                """,
                (start_arg, user_id),
            )

    def get_unique_twitch_user_ids(self) -> list[str]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT twitch_user_id
                FROM subscriptions
                WHERE enabled = TRUE
                  AND COALESCE(category_watch_prefs, '') = ''
                  AND COALESCE(release_watch_prefs, '') = ''
                  AND COALESCE(giveaway_watch_prefs, '') = ''
                  AND twitch_user_id NOT LIKE 'cw:%'
                  AND twitch_user_id NOT LIKE 'drops:%'
                  AND twitch_user_id NOT LIKE 'rel:%'
                  AND twitch_user_id NOT LIKE 'gvw:%'
                  AND twitch_user_id NOT LIKE 'faceit:%'
                  AND twitch_user_id NOT LIKE 'ext:%'
                  AND COALESCE(stream_platform, 'twitch') = 'twitch'
                  AND COALESCE(notify_on_drops, FALSE) = FALSE
                  AND (
                    notify_on_live = TRUE
                    OR notify_on_end = TRUE
                    OR notify_on_category_change = TRUE
                )
                """
            )
            rows = cur.fetchall()
        return [r["twitch_user_id"] for r in rows]

    def get_enabled_external_live_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = TRUE
                  AND notify_on_live = TRUE
                  AND COALESCE(category_watch_prefs, '') = ''
                  AND COALESCE(release_watch_prefs, '') = ''
                  AND COALESCE(giveaway_watch_prefs, '') = ''
                  AND (
                    twitch_user_id LIKE 'ext:%'
                    OR (
                      COALESCE(stream_platform, 'twitch') != ''
                      AND COALESCE(stream_platform, 'twitch') NOT IN (
                        'twitch', 'twitch_team'
                      )
                    )
                  )
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_enabled_team_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = TRUE
                  AND COALESCE(stream_platform, 'twitch') = 'twitch_team'
                  AND COALESCE(category_watch_prefs, '') = ''
                  AND COALESCE(release_watch_prefs, '') = ''
                  AND COALESCE(giveaway_watch_prefs, '') = ''
                  AND (
                    notify_on_live = TRUE
                    OR notify_on_end = TRUE
                    OR notify_on_category_change = TRUE
                  )
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_enabled_category_watch_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = TRUE
                  AND notify_on_live = TRUE
                  AND COALESCE(category_watch_prefs, '') != ''
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def has_any_category_watch_digest(self) -> bool:
        from db.models import category_watch_is_digest, parse_category_watch_prefs

        for sub in self.get_enabled_category_watch_subscriptions():
            if category_watch_is_digest(
                parse_category_watch_prefs(sub.category_watch_prefs)
            ):
                return True
        return False

    def get_enabled_drops_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = TRUE
                  AND notify_on_drops = TRUE
                  AND COALESCE(drops_game_id, '') != ''
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def set_category_watch_live_state(
        self, sub_id: int, live_ids: list[str], *, primed: bool
    ) -> None:
        payload = json.dumps(list(live_ids), ensure_ascii=False)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET category_watch_live_ids = %s, category_watch_primed = %s
                WHERE id = %s
                """,
                (payload, bool(primed), sub_id),
            )

    def get_unique_schedule_reminder_twitch_ids(self) -> list[str]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT twitch_user_id
                FROM subscriptions
                WHERE enabled = TRUE
                  AND (
                    schedule_reminder_minutes > 0
                    OR (
                      notify_on_schedule_cancel = TRUE
                      AND COALESCE(NULLIF(TRIM(schedule_cancel_template), ''), '')
                          <> ''
                    )
                  )
                """
            )
            rows = cur.fetchall()
        return [r["twitch_user_id"] for r in rows]

    def get_enabled_by_twitch_user_id(self, twitch_user_id: str) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE twitch_user_id = %s AND enabled = TRUE
                ORDER BY id
                """,
                (twitch_user_id,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_subs_with_pinned_message(
        self, twitch_user_id: str | None = None
    ) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if twitch_user_id is None:
                cur.execute(
                    """
                    SELECT * FROM subscriptions
                    WHERE pinned_message_id IS NOT NULL
                    ORDER BY id
                    """
                )
            else:
                cur.execute(
                    """
                    SELECT * FROM subscriptions
                    WHERE twitch_user_id = %s
                      AND pinned_message_id IS NOT NULL
                    ORDER BY id
                    """,
                    (twitch_user_id,),
                )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_all_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT DISTINCT owner_id FROM subscriptions ORDER BY owner_id"
            )
            rows = cur.fetchall()
        return [int(r["owner_id"]) for r in rows]

    def get_owners_with_enabled_subscriptions(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT owner_id FROM subscriptions
                WHERE enabled = TRUE AND is_demo = FALSE
                ORDER BY owner_id
                """
            )
            rows = cur.fetchall()
        return [int(r["owner_id"]) for r in rows]

    def upsert_user(self, user_id: int) -> None:
        """Create or refresh a users row.

        Intended callers: /start (and its deep links), successful Stars/OAuth
        apply paths, and tests/scripts. Pref setters must not insert.

        New rows start with topics_enabled (and intro marked sent). Existing
        users keep their flags — ON CONFLICT does not flip topics prefs.
        """
        now = int(datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO users (
                    user_id, bot_blocked, bot_blocked_at, last_interaction_at,
                    topics_enabled, topics_intro_sent
                )
                VALUES (%s, FALSE, NULL, %s, TRUE, TRUE)
                ON CONFLICT (user_id) DO UPDATE SET
                    bot_blocked = FALSE,
                    bot_blocked_at = NULL,
                    last_interaction_at = EXCLUDED.last_interaction_at
                """,
                (user_id, now),
            )

    def remember_username(self, user_id: int, username: str) -> None:
        """Cache @username → user id so admin lookups work for private users.

        Bot API cannot resolve arbitrary private users by username, so the
        mapping is collected from inbound updates instead. A rename removes the
        stale handle, which may later be taken by someone else.
        """
        handle = str(username or "").strip().lstrip("@").lower()
        if not handle or not user_id:
            return
        now = int(datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM user_usernames WHERE user_id = %s AND username <> %s",
                (int(user_id), handle),
            )
            cur.execute(
                """
                INSERT INTO user_usernames (username, user_id, updated_at)
                VALUES (%s, %s, to_timestamp(%s))
                ON CONFLICT (username) DO UPDATE SET
                    user_id = EXCLUDED.user_id,
                    updated_at = EXCLUDED.updated_at
                """,
                (handle, int(user_id), now),
            )

    def get_user_id_by_username(self, username: str) -> int | None:
        handle = str(username or "").strip().lstrip("@").lower()
        if not handle:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT user_id FROM user_usernames WHERE username = %s", (handle,)
            )
            row = cur.fetchone()
        return int(row["user_id"]) if row else None

    def add_chat_publisher(
        self, chat_id: int, user_id: int, granted_by: int
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO chat_publishers (chat_id, user_id, granted_by)
                VALUES (%s, %s, %s)
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                    granted_by = EXCLUDED.granted_by
                """,
                (int(chat_id), int(user_id), int(granted_by)),
            )

    def remove_chat_publisher(self, chat_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM chat_publishers WHERE chat_id = %s AND user_id = %s",
                (int(chat_id), int(user_id)),
            )
            return cur.rowcount > 0

    def list_chat_publishers(self, chat_id: int) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM chat_publishers
                WHERE chat_id = %s
                ORDER BY created_at, user_id
                """,
                (int(chat_id),),
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def is_chat_publisher(self, chat_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM chat_publishers
                WHERE chat_id = %s AND user_id = %s
                """,
                (int(chat_id), int(user_id)),
            )
            row = cur.fetchone()
        return row is not None

    def list_chat_ids_granted_by(self, granted_by: int) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT chat_id FROM chat_publishers
                WHERE granted_by = %s
                ORDER BY chat_id
                """,
                (int(granted_by),),
            )
            rows = cur.fetchall()
        return [int(r["chat_id"]) for r in rows]

    def remember_display_name(
        self, user_id: int, first_name: str, last_name: str = ""
    ) -> None:
        """Cache first/last name → user id for admin lookup (hidden forwards / no @)."""
        if not user_id:
            return
        first = " ".join(str(first_name or "").split())
        last = " ".join(str(last_name or "").split())
        full = " ".join(part for part in (first, last) if part).casefold()
        if not full:
            return
        now = int(datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO user_display_names (
                    user_id, first_name, last_name, full_name, updated_at
                )
                VALUES (%s, %s, %s, %s, to_timestamp(%s))
                ON CONFLICT (user_id) DO UPDATE SET
                    first_name = EXCLUDED.first_name,
                    last_name = EXCLUDED.last_name,
                    full_name = EXCLUDED.full_name,
                    updated_at = EXCLUDED.updated_at
                """,
                (int(user_id), first, last, full, now),
            )

    def find_users_by_display_name(
        self, query: str, *, limit: int = 25
    ) -> list[dict]:
        """Match cached display names (exact full/first/last, or first/last token)."""
        q = " ".join(str(query or "").split()).casefold()
        if not q:
            return []
        cap = max(1, min(int(limit), 50))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT d.user_id, d.first_name, d.last_name, d.full_name, u.username
                FROM user_display_names d
                LEFT JOIN user_usernames u ON u.user_id = d.user_id
                WHERE d.full_name = %s
                   OR d.full_name LIKE %s || ' %%'
                   OR d.full_name LIKE '%% ' || %s
                   OR d.full_name LIKE '%% ' || %s || ' %%'
                ORDER BY
                    CASE
                        WHEN d.full_name = %s THEN 0
                        WHEN d.full_name LIKE %s || ' %%' THEN 1
                        WHEN d.full_name LIKE '%% ' || %s THEN 2
                        ELSE 3
                    END,
                    d.updated_at DESC
                LIMIT %s
                """,
                (q, q, q, q, q, q, q, cap),
            )
            rows = cur.fetchall()
        out: list[dict] = []
        for row in rows:
            out.append(
                {
                    "user_id": int(row["user_id"]),
                    "first_name": str(row["first_name"] or ""),
                    "last_name": str(row["last_name"] or ""),
                    "full_name": str(row["full_name"] or ""),
                    "username": str(row["username"] or ""),
                }
            )
        return out

    def touch_user_interaction(
        self, user_id: int, *, at_unix: int | None = None
    ) -> None:
        """Bump last_interaction_at for an existing user (no insert). Throttled to 1/day."""
        now = int(
            at_unix
            if at_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET last_interaction_at = %s
                WHERE user_id = %s
                  AND (
                    last_interaction_at IS NULL
                    OR last_interaction_at < %s
                  )
                """,
                (now, user_id, now - 86400),
            )

    def get_user_first_seen(self, user_id: int) -> datetime | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT first_seen FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or row["first_seen"] is None:
            return None
        raw = row["first_seen"]
        if isinstance(raw, datetime):
            return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def user_exists(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT 1 FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        return row is not None

    def ping(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("SELECT 1")
            return cur.fetchone() is not None

    def count_users(self) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("SELECT COUNT(*) AS n FROM users")
            row = cur.fetchone()
        return int(row["n"]) if row else 0

    def list_lucky_monthly_candidate_ids(self) -> list[int]:
        """Non-blocked users without lifetime or active Stars (features filtered in app)."""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(bot_blocked, FALSE) = FALSE
                  AND COALESCE(premium_permanent, FALSE) = FALSE
                  AND COALESCE(premium_stars_until, 0)
                      <= EXTRACT(EPOCH FROM NOW())::BIGINT
                ORDER BY user_id
                """
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def count_new_users_since(self, since: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT COUNT(*) AS n FROM users WHERE first_seen >= %s",
                (since_utc,),
            )
            row = cur.fetchone()
        return int(row["n"]) if row else 0

    def count_new_users_between(self, since: datetime, until: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        until_utc = until.astimezone(timezone.utc) if until.tzinfo else until.replace(tzinfo=timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT COUNT(*) AS n FROM users WHERE first_seen >= %s AND first_seen < %s",
                (since_utc, until_utc),
            )
            row = cur.fetchone()
        return int(row["n"]) if row else 0

    def count_stars_payers_since(self, since: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM users
                WHERE premium_stars_paid_at IS NOT NULL
                  AND premium_stars_paid_at >= %s
                """,
                (since_utc,),
            )
            row = cur.fetchone()
        return int(row["n"]) if row else 0

    def count_stars_payers_between(self, since: datetime, until: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        until_utc = until.astimezone(timezone.utc) if until.tzinfo else until.replace(tzinfo=timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM users
                WHERE premium_stars_paid_at IS NOT NULL
                  AND premium_stars_paid_at >= %s
                  AND premium_stars_paid_at < %s
                """,
                (since_utc, until_utc),
            )
            row = cur.fetchone()
        return int(row["n"]) if row else 0

    def record_premium_purchase(
        self,
        *,
        user_id: int,
        charge_id: str,
        kind: str,
        stars: int,
        features: str = "",
        until_unix: int = 0,
        source: str = "",
        source_feature: str = "",
        is_renewal: bool = False,
    ) -> bool:
        cid = str(charge_id or "").strip()
        if int(user_id) <= 0 or not cid:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO premium_purchases (
                    user_id, charge_id, kind, stars, features, until_unix,
                    source, source_feature, is_renewal
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (charge_id) DO NOTHING
                """,
                (
                    int(user_id),
                    cid,
                    str(kind or "").strip() or "unknown",
                    max(0, int(stars or 0)),
                    str(features or "").strip(),
                    max(0, int(until_unix or 0)),
                    str(source or "").strip(),
                    str(source_feature or "").strip(),
                    bool(is_renewal),
                ),
            )
            return int(cur.rowcount or 0) > 0

    def _premium_purchase_from_row(self, r) -> PremiumPurchase:
        paid = r["paid_at"]
        paid_s = (
            paid.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if hasattr(paid, "astimezone")
            else str(paid or "")
        )
        keys = r.keys()
        return PremiumPurchase(
            id=int(r["id"]),
            user_id=int(r["user_id"]),
            charge_id=str(r["charge_id"] or ""),
            kind=str(r["kind"] or ""),
            stars=int(r["stars"] or 0),
            features=str(r["features"] or ""),
            until_unix=int(r["until_unix"] or 0),
            source=str(r["source"] or ""),
            source_feature=str(r["source_feature"] or ""),
            paid_at=paid_s,
            is_renewal=bool(r["is_renewal"]) if "is_renewal" in keys else False,
            user_refund=bool(r["user_refund"]) if "user_refund" in keys else False,
        )

    def get_premium_purchase_by_charge(self, charge_id: str) -> PremiumPurchase | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal, user_refund
                FROM premium_purchases
                WHERE charge_id = %s
                """,
                (cid,),
            )
            r = cur.fetchone()
        if not r:
            return None
        return self._premium_purchase_from_row(r)

    def get_premium_purchase_by_id(self, purchase_id: int) -> PremiumPurchase | None:
        pid = int(purchase_id or 0)
        if pid <= 0:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal, user_refund
                FROM premium_purchases
                WHERE id = %s
                """,
                (pid,),
            )
            r = cur.fetchone()
        if not r:
            return None
        return self._premium_purchase_from_row(r)

    def list_premium_purchases_for_user(
        self,
        user_id: int,
        *,
        paid_after_unix: int | None = None,
        exclude_user_refund: bool = True,
    ) -> list[PremiumPurchase]:
        uid = int(user_id or 0)
        if uid <= 0:
            return []
        clauses = ["user_id = %s"]
        params: list[object] = [uid]
        if exclude_user_refund:
            clauses.append("COALESCE(user_refund, FALSE) = FALSE")
        if paid_after_unix is not None and int(paid_after_unix) > 0:
            clauses.append("paid_at >= to_timestamp(%s)")
            params.append(int(paid_after_unix))
        where = " AND ".join(clauses)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal, user_refund
                FROM premium_purchases
                WHERE {where}
                ORDER BY paid_at DESC, id DESC
                """,
                params,
            )
            rows = cur.fetchall()
        return [self._premium_purchase_from_row(r) for r in rows]

    def set_premium_purchase_user_refund(
        self, charge_id: str, *, user_refund: bool = True
    ) -> bool:
        cid = str(charge_id or "").strip()
        if not cid:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE premium_purchases
                SET user_refund = %s
                WHERE charge_id = %s
                """,
                (bool(user_refund), cid),
            )
            return int(cur.rowcount or 0) > 0

    def get_premium_refund_surcharge(self, user_id: int) -> dict[str, int]:
        import json

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COALESCE(premium_refund_surcharge, '') AS premium_refund_surcharge
                FROM users WHERE user_id = %s
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
        if not row:
            return {}
        raw = str(row["premium_refund_surcharge"] or "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, int] = {}
        for k, v in data.items():
            key = str(k or "").strip()
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            if key and n > 0:
                out[key] = n
        return out

    def set_premium_refund_surcharge(
        self, user_id: int, surcharge: dict[str, int]
    ) -> None:
        import json

        clean = {
            str(k).strip(): int(v)
            for k, v in (surcharge or {}).items()
            if str(k).strip() and int(v) > 0
        }
        blob = json.dumps(clean, separators=(",", ":"), sort_keys=True) if clean else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_refund_surcharge = %s
                WHERE user_id = %s
                """,
                (blob, int(user_id)),
            )

    _PREMIUM_PAY_ATTR_TTL_SEC = 24 * 3600

    def set_premium_pay_attribution(
        self, user_id: int, source: str, feature: str = ""
    ) -> None:
        src = str(source or "").strip()
        if not src:
            return
        import time

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_attr_source = %s,
                    premium_attr_feature = %s,
                    premium_attr_at = %s
                WHERE user_id = %s
                """,
                (src, str(feature or "").strip(), int(time.time()), int(user_id)),
            )

    def get_premium_pay_attribution(self, user_id: int) -> dict[str, str] | None:
        import time

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COALESCE(premium_attr_source, '') AS premium_attr_source,
                       COALESCE(premium_attr_feature, '') AS premium_attr_feature,
                       COALESCE(premium_attr_at, 0) AS premium_attr_at
                FROM users WHERE user_id = %s
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        source = str(row["premium_attr_source"] or "").strip()
        if not source:
            return None
        at = int(row["premium_attr_at"] or 0)
        if at and (time.time() - at) > self._PREMIUM_PAY_ATTR_TTL_SEC:
            self.clear_premium_pay_attribution(user_id)
            return None
        out: dict[str, str] = {"source": source}
        feature = str(row["premium_attr_feature"] or "").strip()
        if feature:
            out["feature"] = feature
        return out

    def clear_premium_pay_attribution(self, user_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET premium_attr_source = '',
                    premium_attr_feature = '',
                    premium_attr_at = 0
                WHERE user_id = %s
                """,
                (int(user_id),),
            )

    def list_undigested_premium_purchases(self) -> list[PremiumPurchase]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal
                FROM premium_purchases
                WHERE digest_sent_at IS NULL
                ORDER BY paid_at, id
                """
            )
            rows = cur.fetchall()
        out: list[PremiumPurchase] = []
        for r in rows:
            paid = r["paid_at"]
            paid_s = (
                paid.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                if hasattr(paid, "astimezone")
                else str(paid or "")
            )
            out.append(
                PremiumPurchase(
                    id=int(r["id"]),
                    user_id=int(r["user_id"]),
                    charge_id=str(r["charge_id"] or ""),
                    kind=str(r["kind"] or ""),
                    stars=int(r["stars"] or 0),
                    features=str(r["features"] or ""),
                    until_unix=int(r["until_unix"] or 0),
                    source=str(r["source"] or ""),
                    source_feature=str(r["source_feature"] or ""),
                    paid_at=paid_s,
                    is_renewal=bool(r["is_renewal"]) if "is_renewal" in r.keys() else False,
                )
            )
        return out

    def mark_premium_purchases_digested(self, purchase_ids: list[int]) -> int:
        ids = [int(i) for i in purchase_ids if int(i) > 0]
        if not ids:
            return 0
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE premium_purchases
                SET digest_sent_at = NOW()
                WHERE digest_sent_at IS NULL AND id = ANY(%s)
                """,
                (ids,),
            )
            return int(cur.rowcount or 0)

    def list_active_trial_users(self, *, now_unix: int | None = None) -> list[tuple[int, int]]:
        now = int(now_unix if now_unix is not None else datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, COALESCE(premium_trial_until, 0) AS premium_trial_until
                FROM users
                WHERE COALESCE(premium_trial_until, 0) > %s
                ORDER BY premium_trial_until, user_id
                """,
                (now,),
            )
            rows = cur.fetchall()
        return [(int(r["user_id"]), int(r["premium_trial_until"])) for r in rows]

    def list_expired_trial_users(self, *, now_unix: int | None = None) -> list[tuple[int, int]]:
        now = int(now_unix if now_unix is not None else datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, COALESCE(premium_trial_until, 0) AS premium_trial_until
                FROM users
                WHERE COALESCE(premium_trial_until, 0) > 0
                  AND COALESCE(premium_trial_until, 0) <= %s
                ORDER BY premium_trial_until, user_id
                """,
                (now,),
            )
            rows = cur.fetchall()
        return [(int(r["user_id"]), int(r["premium_trial_until"])) for r in rows]

    def set_referred_by(self, user_id: int, referrer_id: int) -> bool:
        if user_id == referrer_id or referrer_id <= 0:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET referred_by = %s
                WHERE user_id = %s
                  AND (referred_by IS NULL OR referred_by = 0)
                """,
                (referrer_id, user_id),
            )
            return cur.rowcount > 0

    def get_referred_by(self, user_id: int) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT referred_by FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or row["referred_by"] is None:
            return None
        value = int(row["referred_by"])
        return value if value > 0 else None

    def add_referral_credit(
        self,
        *,
        referrer_id: int,
        invitee_id: int,
        charge_id: str,
        stars_paid: int,
        commission_stars: int,
    ) -> bool:
        if referrer_id <= 0 or invitee_id <= 0 or not charge_id:
            return False
        if commission_stars <= 0 or stars_paid <= 0:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO referral_credits (
                    referrer_id, invitee_id, charge_id, stars_paid, commission_stars
                )
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (charge_id) DO NOTHING
                RETURNING id
                """,
                (
                    referrer_id,
                    invitee_id,
                    charge_id,
                    int(stars_paid),
                    int(commission_stars),
                ),
            )
            return cur.fetchone() is not None

    def get_referral_stats(self, user_id: int) -> ReferralStats:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT COUNT(*) AS n FROM users WHERE referred_by = %s",
                (user_id,),
            )
            invited = cur.fetchone()["n"]
            cur.execute(
                "SELECT COUNT(*) AS n FROM referral_credits WHERE referrer_id = %s",
                (user_id,),
            )
            payments = cur.fetchone()["n"]
            cur.execute(
                """
                SELECT COALESCE(SUM(commission_stars), 0) AS n
                FROM referral_credits WHERE referrer_id = %s
                """,
                (user_id,),
            )
            earned = cur.fetchone()["n"]
            cur.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS n
                FROM referral_withdrawals
                WHERE user_id = %s AND status IN ('pending', 'paid')
                """,
                (user_id,),
            )
            withdrawn = cur.fetchone()["n"]
        available = max(0, int(earned) - int(withdrawn))
        return ReferralStats(
            invited=int(invited),
            payments=int(payments),
            available_stars=available,
        )

    def request_referral_withdrawal(self, user_id: int, amount: int) -> int | None:
        amount = int(amount)
        if amount <= 0:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COALESCE(SUM(commission_stars), 0) AS n
                FROM referral_credits WHERE referrer_id = %s
                """,
                (user_id,),
            )
            earned = cur.fetchone()["n"]
            cur.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS n
                FROM referral_withdrawals
                WHERE user_id = %s AND status IN ('pending', 'paid')
                """,
                (user_id,),
            )
            withdrawn = cur.fetchone()["n"]
            available = int(earned) - int(withdrawn)
            if amount > available:
                return None
            cur.execute(
                """
                INSERT INTO referral_withdrawals (user_id, amount, status)
                VALUES (%s, %s, 'pending')
                RETURNING id
                """,
                (user_id, amount),
            )
            row = cur.fetchone()
            return int(row["id"]) if row else None

    def get_referral_withdrawal(self, withdrawal_id: int) -> ReferralWithdrawal | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals WHERE id = %s
                """,
                (withdrawal_id,),
            )
            row = cur.fetchone()
        return _row_to_referral_withdrawal(row) if row else None

    def list_referral_withdrawals(
        self, user_id: int, *, limit: int = 20
    ) -> list[ReferralWithdrawal]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals
                WHERE user_id = %s
                ORDER BY id DESC
                LIMIT %s
                """,
                (user_id, int(limit)),
            )
            rows = cur.fetchall()
        return [_row_to_referral_withdrawal(r) for r in rows]

    def list_pending_referral_withdrawals(self) -> list[ReferralWithdrawal]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals
                WHERE status = 'pending'
                ORDER BY id ASC
                """
            )
            rows = cur.fetchall()
        return [_row_to_referral_withdrawal(r) for r in rows]

    def add_alert_history(
        self,
        owner_id: int,
        *,
        subscription_id: int | None,
        twitch_username: str,
        alert_type: str,
        message_text: str = "",
        twitch_user_id: str = "",
        stream_id: str = "",
        vod_id: str = "",
        vod_offset_seconds: int | None = None,
    ) -> None:
        from premium import ALERT_HISTORY_PREMIUM_DAYS

        cutoff = datetime.now(timezone.utc) - timedelta(days=ALERT_HISTORY_PREMIUM_DAYS)
        body = (message_text or "").strip()
        if len(body) > 4096:
            body = body[:4096]
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO alert_history (
                    owner_id, subscription_id, twitch_username, alert_type, message_text,
                    twitch_user_id, stream_id, vod_id, vod_offset_seconds
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    owner_id,
                    subscription_id,
                    (twitch_username or "").strip() or "—",
                    (alert_type or "").strip() or "live",
                    body,
                    (twitch_user_id or "").strip(),
                    (stream_id or "").strip(),
                    (vod_id or "").strip(),
                    vod_offset_seconds,
                ),
            )
            cur.execute(
                """
                DELETE FROM alert_history
                WHERE owner_id = %s AND sent_at < %s
                """,
                (owner_id, cutoff),
            )

    def set_alert_history_vod_id(self, history_id: int, vod_id: str) -> None:
        vid = (vod_id or "").strip()
        if not vid:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE alert_history SET vod_id = %s WHERE id = %s",
                (vid, int(history_id)),
            )

    def set_alert_history_viewed(
        self, owner_id: int, history_id: int, *, viewed: bool
    ) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE alert_history
                SET viewed = %s
                WHERE id = %s AND owner_id = %s
                """,
                (bool(viewed), int(history_id), int(owner_id)),
            )
            return cur.rowcount > 0

    def set_alert_history_viewed_below(
        self, owner_id: int, history_id: int, *, viewed: bool = True
    ) -> int:
        # History UI is newest-first (id DESC); "below" = this row and older (id <=).
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE alert_history
                SET viewed = %s
                WHERE owner_id = %s AND id <= %s
                """,
                (bool(viewed), int(owner_id), int(history_id)),
            )
            return int(cur.rowcount)

    def list_alert_history(
        self,
        owner_id: int,
        *,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[AlertHistoryEntry]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if since is not None:
                if since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)
                cur.execute(
                    """
                    SELECT id, owner_id, subscription_id, twitch_username,
                           alert_type, message_text, sent_at,
                           twitch_user_id, stream_id, vod_id, vod_offset_seconds,
                           viewed
                    FROM alert_history
                    WHERE owner_id = %s AND sent_at >= %s
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (owner_id, since.astimezone(timezone.utc), int(limit)),
                )
            else:
                cur.execute(
                    """
                    SELECT id, owner_id, subscription_id, twitch_username,
                           alert_type, message_text, sent_at,
                           twitch_user_id, stream_id, vod_id, vod_offset_seconds,
                           viewed
                    FROM alert_history
                    WHERE owner_id = %s
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (owner_id, int(limit)),
                )
            rows = cur.fetchall()
        return [_row_to_alert_history(r) for r in rows]

    def add_ai_subscription_log(
        self,
        user_id: int,
        *,
        prompt_text: str,
        outcome: str,
        reject_reason: str | None = None,
        alert_type: str = "",
        twitch_login: str = "",
        dest: str = "",
        source: str = "groq",
    ) -> None:
        text = (prompt_text or "").strip()
        if len(text) > 2000:
            text = text[:2000]
        out = (outcome or "").strip().lower() or "rejected"
        reason = (reject_reason or "").strip().lower() or None
        src = (source or "").strip().lower() or "groq"
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO ai_subscription_log (
                    user_id, prompt_text, outcome, reject_reason,
                    alert_type, twitch_login, dest, source
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    int(user_id),
                    text,
                    out,
                    reason,
                    (alert_type or "").strip().lower(),
                    (twitch_login or "").strip().lower(),
                    (dest or "").strip().lower(),
                    src,
                ),
            )

    def add_alert_delivery_log(
        self,
        owner_id: int,
        *,
        subscription_id: int | None,
        dest_type: str,
        chat_id: int,
        message_id: int | None = None,
        thread_id: int | None = None,
        twitch_username: str = "",
        alert_type: str = "live",
        twitch_user_id: str = "",
        stream_id: str = "",
    ) -> None:
        dest = (dest_type or "").strip().lower() or "group"
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO alert_delivery_log (
                    owner_id, subscription_id, dest_type, chat_id, message_id,
                    thread_id, twitch_username, alert_type, twitch_user_id, stream_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    int(owner_id),
                    int(subscription_id) if subscription_id is not None else None,
                    dest,
                    int(chat_id),
                    int(message_id) if message_id is not None else None,
                    int(thread_id) if thread_id is not None else None,
                    (twitch_username or "").strip() or "—",
                    (alert_type or "").strip() or "live",
                    (twitch_user_id or "").strip(),
                    (stream_id or "").strip(),
                ),
            )

    def list_alert_delivery_log(
        self,
        *,
        owner_id: int | None = None,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list:
        clauses: list[str] = []
        params: list[Any] = []
        if owner_id is not None:
            clauses.append("owner_id = %s")
            params.append(int(owner_id))
        if since is not None:
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            clauses.append("sent_at >= %s")
            params.append(since.astimezone(timezone.utc))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT id, owner_id, subscription_id, dest_type, chat_id, message_id,
                       thread_id, twitch_username, alert_type, twitch_user_id,
                       stream_id, sent_at
                FROM alert_delivery_log
                {where}
                ORDER BY id DESC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
        return [_row_to_alert_delivery_log(r) for r in rows]

    def list_alert_delivery_log_for_subscription(
        self, subscription_id: int
    ) -> list[AlertDeliveryLogEntry]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, subscription_id, dest_type, chat_id, message_id,
                       thread_id, twitch_username, alert_type, twitch_user_id,
                       stream_id, sent_at
                FROM alert_delivery_log
                WHERE subscription_id = %s
                ORDER BY id
                """,
                (int(subscription_id),),
            )
            rows = cur.fetchall()
        return [_row_to_alert_delivery_log(r) for r in rows]

    def resolve_referral_withdrawal(
        self, withdrawal_id: int, status: str
    ) -> ReferralWithdrawal | None:
        if status not in ("paid", "rejected"):
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE referral_withdrawals
                SET status = %s, resolved_at = NOW()
                WHERE id = %s AND status = 'pending'
                RETURNING id, user_id, amount, status, created_at, resolved_at
                """,
                (status, withdrawal_id),
            )
            row = cur.fetchone()
        return _row_to_referral_withdrawal(row) if row else None

    def set_bot_blocked(self, user_id: int, blocked: bool) -> None:
        now = int(datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            cur = self._cursor(conn)
            if blocked:
                cur.execute(
                    """
                    UPDATE users SET
                        bot_blocked = TRUE,
                        bot_blocked_at = CASE
                            WHEN COALESCE(bot_blocked, FALSE) = TRUE
                             AND bot_blocked_at IS NOT NULL
                            THEN bot_blocked_at
                            ELSE %s
                        END
                    WHERE user_id = %s
                    """,
                    (now, user_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE users SET
                        bot_blocked = FALSE,
                        bot_blocked_at = NULL
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )

    def is_bot_blocked(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT bot_blocked FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return False
        return bool(row["bot_blocked"])

    def get_bot_blocked_at(self, user_id: int) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT bot_blocked_at FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or row["bot_blocked_at"] is None:
            return None
        return int(row["bot_blocked_at"])

    def set_bot_blocked_at(self, user_id: int, blocked_at_unix: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET bot_blocked_at = %s
                WHERE user_id = %s AND COALESCE(bot_blocked, FALSE) = TRUE
                """,
                (int(blocked_at_unix), user_id),
            )

    def set_welcome_demo_due_at(self, user_id: int, due_at_unix: int | None) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE users SET welcome_demo_due_at = %s WHERE user_id = %s",
                (None if due_at_unix is None else int(due_at_unix), user_id),
            )

    def get_welcome_demo_due_at(self, user_id: int) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT welcome_demo_due_at FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or row["welcome_demo_due_at"] is None:
            return None
        return int(row["welcome_demo_due_at"])

    def clear_welcome_demo_due_at(self, user_id: int) -> None:
        self.set_welcome_demo_due_at(user_id, None)

    def list_due_welcome_demo_offers(
        self, *, now_unix: int | None = None, limit: int = 100
    ) -> list[int]:
        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        lim = max(1, min(int(limit), 500))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT u.user_id
                FROM users u
                WHERE u.welcome_demo_due_at IS NOT NULL
                  AND u.welcome_demo_due_at <= %s
                  AND COALESCE(u.bot_blocked, FALSE) = FALSE
                  AND NOT EXISTS (
                      SELECT 1 FROM subscriptions s WHERE s.owner_id = u.user_id
                  )
                ORDER BY u.welcome_demo_due_at ASC
                LIMIT %s
                """,
                (now, lim),
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def try_claim_engagement_nudge_day(
        self, user_id: int, *, day: str | None = None
    ) -> bool:
        """Claim today's engagement-nudge slot. False if already claimed for ``day``."""
        day_s = (
            day
            if day is not None
            else datetime.now(timezone.utc).date().isoformat()
        )
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET engagement_nudge_day = %s
                WHERE user_id = %s
                  AND (
                      engagement_nudge_day IS NULL
                      OR engagement_nudge_day <> %s
                  )
                """,
                (day_s, int(user_id), day_s),
            )
            return cur.rowcount > 0

    def schedule_wizard_draft_remind_once(
        self, user_id: int, due_at_unix: int
    ) -> bool:
        """Schedule one-shot unfinished-wizard remind. False if already used."""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET wizard_draft_remind_due_at = %s
                WHERE user_id = %s
                  AND COALESCE(wizard_draft_reminded, FALSE) = FALSE
                  AND wizard_draft_remind_due_at IS NULL
                """,
                (int(due_at_unix), int(user_id)),
            )
            return cur.rowcount > 0

    def get_wizard_draft_remind_due_at(self, user_id: int) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT wizard_draft_remind_due_at FROM users WHERE user_id = %s",
                (int(user_id),),
            )
            row = cur.fetchone()
        if not row or row["wizard_draft_remind_due_at"] is None:
            return None
        return int(row["wizard_draft_remind_due_at"])

    def claim_due_wizard_draft_reminds(
        self, *, now_unix: int | None = None, limit: int = 100
    ) -> list[int]:
        """Mark due wizard-draft reminds as done and return user ids (send or skip)."""
        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        lim = max(1, min(int(limit), 500))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id
                FROM users
                WHERE wizard_draft_remind_due_at IS NOT NULL
                  AND wizard_draft_remind_due_at <= %s
                  AND COALESCE(wizard_draft_reminded, FALSE) = FALSE
                  AND COALESCE(bot_blocked, FALSE) = FALSE
                ORDER BY wizard_draft_remind_due_at ASC
                LIMIT %s
                """,
                (now, lim),
            )
            rows = cur.fetchall()
            out: list[int] = []
            for row in rows:
                uid = int(row["user_id"])
                cur.execute(
                    """
                    UPDATE users
                    SET wizard_draft_reminded = TRUE,
                        wizard_draft_remind_due_at = NULL
                    WHERE user_id = %s
                      AND COALESCE(wizard_draft_reminded, FALSE) = FALSE
                    """,
                    (uid,),
                )
                if cur.rowcount > 0:
                    out.append(uid)
            return out

    def list_blocked_user_ids(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT user_id FROM users WHERE COALESCE(bot_blocked, FALSE) = TRUE"
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def delete_user_data(self, user_id: int) -> bool:
        uid = int(user_id)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("SELECT 1 FROM users WHERE user_id = %s", (uid,))
            if not cur.fetchone():
                return False
            cur.execute(
                "SELECT id FROM subscriptions WHERE owner_id = %s", (uid,)
            )
            sub_ids = [int(r["id"]) for r in cur.fetchall()]
            if sub_ids:
                cur.execute(
                    "DELETE FROM alert_share_tokens WHERE source_sub_id = ANY(%s)",
                    (sub_ids,),
                )
                cur.execute(
                    "DELETE FROM alert_history WHERE subscription_id = ANY(%s)",
                    (sub_ids,),
                )
                cur.execute(
                    "DELETE FROM alert_delivery_log WHERE subscription_id = ANY(%s)",
                    (sub_ids,),
                )
            cur.execute("DELETE FROM alert_history WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM alert_delivery_log WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM ai_subscription_log WHERE user_id = %s", (uid,))
            cur.execute(
                "DELETE FROM deleted_subscriptions_cart WHERE owner_id = %s", (uid,)
            )
            cur.execute("DELETE FROM subscriptions WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM twitch_sync WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM steam_sync WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM whisper_alerts WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM collab_alerts WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM follow_monitor_events WHERE owner_id = %s", (uid,))
            cur.execute(
                "DELETE FROM follow_monitor_followers WHERE owner_id = %s", (uid,)
            )
            cur.execute("DELETE FROM follow_monitor WHERE owner_id = %s", (uid,))
            cur.execute(
                "DELETE FROM channel_stats_samples WHERE owner_id = %s", (uid,)
            )
            cur.execute("DELETE FROM channel_stats_track WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM chat_auth WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM audio_watch WHERE owner_id = %s", (uid,))
            cur.execute("DELETE FROM chat_send_daily WHERE owner_id = %s", (uid,))
            cur.execute(
                "DELETE FROM user_beta_enrollments WHERE user_id = %s", (uid,)
            )
            cur.execute(
                """
                DELETE FROM referral_credits
                WHERE referrer_id = %s OR invitee_id = %s
                """,
                (uid, uid),
            )
            cur.execute(
                "DELETE FROM referral_withdrawals WHERE user_id = %s", (uid,)
            )
            cur.execute(
                "DELETE FROM broadcast_feedback WHERE user_id = %s", (uid,)
            )
            cur.execute(
                "DELETE FROM broadcast_deliveries WHERE user_id = %s", (uid,)
            )
            cur.execute(
                "DELETE FROM premium_channels WHERE owner_telegram_id = %s", (uid,)
            )
            cur.execute("DELETE FROM unreachable_chats WHERE chat_id = %s", (uid,))
            cur.execute(
                "UPDATE users SET referred_by = NULL WHERE referred_by = %s", (uid,)
            )
            cur.execute("DELETE FROM users WHERE user_id = %s", (uid,))
        return True

    def purge_expired_blocked_users(
        self, *, now_unix: int | None = None, retention_days: int | None = None
    ) -> int:
        from config import BLOCKED_USER_RETENTION_DAYS

        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        days = int(
            BLOCKED_USER_RETENTION_DAYS if retention_days is None else retention_days
        )
        cutoff = now - max(0, days) * 86400
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(bot_blocked, FALSE) = TRUE
                  AND bot_blocked_at IS NOT NULL
                  AND bot_blocked_at <= %s
                """,
                (cutoff,),
            )
            ids = [int(r["user_id"]) for r in cur.fetchall()]
        removed = 0
        for uid in ids:
            if self.delete_user_data(uid):
                removed += 1
        return removed

    def purge_inactive_users(
        self,
        *,
        now_unix: int | None = None,
        retention_days: int | None = None,
        keep_user_ids: frozenset[int] | set[int] | None = None,
    ) -> int:
        """Delete users with no inbound interaction for retention_days (blocked or not).

        Keeps bot admins and users with active paid Premium (permanent / Stars / trial).
        """
        from config import ADMIN_USER_IDS, INACTIVE_USER_RETENTION_DAYS

        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        days = int(
            INACTIVE_USER_RETENTION_DAYS
            if retention_days is None
            else retention_days
        )
        cutoff = now - max(0, days) * 86400
        keep = set(ADMIN_USER_IDS)
        if keep_user_ids:
            keep.update(int(x) for x in keep_user_ids)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(
                        last_interaction_at,
                        EXTRACT(EPOCH FROM first_seen)::BIGINT,
                        0
                      ) <= %s
                  AND COALESCE(premium_permanent, FALSE) = FALSE
                  AND COALESCE(premium_stars_until, 0) <= %s
                  AND COALESCE(premium_trial_until, 0) <= %s
                """,
                (cutoff, now, now),
            )
            ids = [
                int(r["user_id"])
                for r in cur.fetchall()
                if int(r["user_id"]) not in keep
            ]
        removed = 0
        for uid in ids:
            if self.delete_user_data(uid):
                removed += 1
        return removed

    def set_chat_unreachable(self, chat_id: int, unreachable: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if unreachable:
                cur.execute(
                    """
                    INSERT INTO unreachable_chats (chat_id) VALUES (%s)
                    ON CONFLICT (chat_id) DO NOTHING
                    """,
                    (chat_id,),
                )
            else:
                cur.execute(
                    "DELETE FROM unreachable_chats WHERE chat_id = %s",
                    (chat_id,),
                )

    def is_chat_unreachable(self, chat_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT 1 FROM unreachable_chats WHERE chat_id = %s",
                (chat_id,),
            )
            row = cur.fetchone()
        return row is not None

    def save_manual_alert_request(
        self,
        owner_id: int,
        sub_id: int,
        alert_type: str,
        is_test: bool = False,
        event_key: str = "",
        stream_snapshot: str = "",
    ) -> bool:
        key = (
            int(owner_id),
            int(sub_id),
            str(alert_type or "live"),
            bool(is_test),
            str(event_key or ""),
        )
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id FROM manual_alert_requests
                WHERE owner_id = %s AND sub_id = %s AND alert_type = %s
                  AND is_test = %s AND event_key = %s
                """,
                key,
            )
            if cur.fetchone() is not None:
                return False
            cur.execute(
                "DELETE FROM manual_alert_requests WHERE owner_id = %s", (key[0],)
            )
            cur.execute(
                """
                INSERT INTO manual_alert_requests
                    (owner_id, sub_id, alert_type, is_test, event_key,
                     stream_snapshot)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (*key, str(stream_snapshot or "")),
            )
            return True

    def get_manual_alert_request(self, owner_id: int) -> dict | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM manual_alert_requests
                WHERE owner_id = %s ORDER BY id DESC LIMIT 1
                """,
                (int(owner_id),),
            )
            row = cur.fetchone()
        if row is None:
            return None
        keys = set(row.keys())
        return {
            "id": int(row["id"]),
            "owner_id": int(row["owner_id"]),
            "sub_id": int(row["sub_id"]),
            "alert_type": str(row["alert_type"] or "live"),
            "is_test": bool(row["is_test"]) if "is_test" in keys else False,
            "event_key": str(row["event_key"]) if "event_key" in keys else "",
            "stream_snapshot": str(row["stream_snapshot"] or "")
            if "stream_snapshot" in keys
            else "",
        }

    def clear_manual_alert_request(self, owner_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM manual_alert_requests WHERE owner_id = %s",
                (int(owner_id),),
            )

    def save_manual_alert_text(
        self,
        sub_id: int,
        owner_id: int,
        text: str,
        stream_id: str = "",
    ) -> None:
        """Keep the hand-written template for this stream until a new stream id replaces it."""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET manual_alert_text = %s, manual_alert_stream_id = %s
                WHERE id = %s AND owner_id = %s
                """,
                (str(text or ""), str(stream_id or ""), int(sub_id), int(owner_id)),
            )

    def pause_delivery_for_chat(self, chat_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET enabled = FALSE, delivery_paused = TRUE
                WHERE chat_id = %s AND enabled = TRUE
                """,
                (chat_id,),
            )
            return int(cur.rowcount)

    def pause_delivery_for_subscription(self, sub_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET enabled = FALSE, delivery_paused = TRUE
                WHERE id = %s
                """,
                (int(sub_id),),
            )
            return int(cur.rowcount or 0) > 0

    def get_enabled_subscriptions_by_chat_id(
        self, chat_id: int
    ) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE chat_id = %s AND enabled = TRUE
                ORDER BY id
                """,
                (chat_id,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def list_delivery_paused_for_chat(self, chat_id: int) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE chat_id = %s AND COALESCE(delivery_paused, FALSE) = TRUE
                ORDER BY id
                """,
                (chat_id,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def clear_delivery_paused(self, sub_id: int, *, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET delivery_paused = FALSE, enabled = %s
                WHERE id = %s
                """,
                (bool(enabled), sub_id),
            )

    def get_notify_user_ids(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                UNION
                SELECT DISTINCT owner_id FROM subscriptions
                """
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def _update_recipients(self, pref_column: str) -> list[int]:
        # Missing users row → opt-in defaults (receive=true, blocked=false).
        if pref_column not in (
            "receive_bot_updates",
            "receive_availability_updates",
            "receive_other_updates",
            "receive_promo_updates",
        ):
            raise ValueError(f"invalid recipient pref: {pref_column}")
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT DISTINCT ids.uid AS user_id
                FROM (
                    SELECT user_id AS uid FROM users
                    UNION
                    SELECT owner_id AS uid FROM subscriptions
                ) AS ids
                LEFT JOIN users u ON u.user_id = ids.uid
                WHERE COALESCE(u.bot_blocked, FALSE) = FALSE
                  AND COALESCE(u.{pref_column}, TRUE) = TRUE
                """
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def get_bot_update_recipients(self) -> list[int]:
        return self._update_recipients("receive_bot_updates")

    def get_availability_recipients(self) -> list[int]:
        return self._update_recipients("receive_availability_updates")

    def get_other_recipients(self) -> list[int]:
        return self._update_recipients("receive_other_updates")

    def get_promo_recipients(self) -> list[int]:
        return self._update_recipients("receive_promo_updates")

    def get_receive_bot_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT receive_bot_updates FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return True
        return bool(row["receive_bot_updates"])

    def set_receive_bot_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    receive_bot_updates = %s
                WHERE user_id = %s
                """,
                (enabled, user_id),
            )

    def get_receive_availability_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT receive_availability_updates FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return True
        return bool(row["receive_availability_updates"])

    def set_receive_availability_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    receive_availability_updates = %s
                WHERE user_id = %s
                """,
                (enabled, user_id),
            )

    def get_receive_other_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT receive_other_updates FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return True
        return bool(row["receive_other_updates"])

    def set_receive_other_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    receive_other_updates = %s
                WHERE user_id = %s
                """,
                (enabled, user_id),
            )

    def get_receive_promo_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT receive_promo_updates FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return True
        return bool(row["receive_promo_updates"])

    def set_receive_promo_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    receive_promo_updates = %s
                WHERE user_id = %s
                """,
                (enabled, user_id),
            )

    def get_receive_sync_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT receive_sync_updates FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return True
        return bool(row["receive_sync_updates"])

    def set_receive_sync_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    receive_sync_updates = %s
                WHERE user_id = %s
                """,
                (enabled, user_id),
            )

    def get_receive_beta_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT receive_beta_updates FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return False
        return bool(row["receive_beta_updates"])

    def set_receive_beta_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    receive_beta_updates = %s
                WHERE user_id = %s
                """,
                (enabled, user_id),
            )

    def get_beta_update_recipients(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT ids.uid AS user_id
                FROM (
                    SELECT user_id AS uid FROM users
                    UNION
                    SELECT owner_id AS uid FROM subscriptions
                ) AS ids
                LEFT JOIN users u ON u.user_id = ids.uid
                WHERE COALESCE(u.bot_blocked, FALSE) = FALSE
                  AND COALESCE(u.receive_beta_updates, FALSE) = TRUE
                """
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def get_notifications_paused_until(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT notifications_paused_until FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return 0
        return int(row["notifications_paused_until"] or 0)

    def set_notifications_paused_until(self, user_id: int, until_ts: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    notifications_paused_until = %s
                WHERE user_id = %s
                """,
                (int(until_ts), user_id),
            )

    def mark_template_typo_notice_sent(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET template_typo_notice_sent = TRUE
                WHERE user_id = %s
                  AND COALESCE(template_typo_notice_sent, FALSE) = FALSE
                """,
                (user_id,),
            )
            return bool(cur.rowcount)

    def mark_topics_intro_sent(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET topics_intro_sent = TRUE
                WHERE user_id = %s
                  AND COALESCE(topics_intro_sent, FALSE) = FALSE
                """,
                (user_id,),
            )
            return bool(cur.rowcount)

    def set_topics_intro_sent(self, user_id: int, sent: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users
                SET topics_intro_sent = %s
                WHERE user_id = %s
                """,
                (bool(sent), user_id),
            )

    def get_global_ignore_keywords(self, user_id: int) -> str:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT global_ignore_keywords FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return ""
        return str(row["global_ignore_keywords"] or "")

    def set_global_ignore_keywords(self, user_id: int, keywords: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    global_ignore_keywords = %s
                WHERE user_id = %s
                """,
                (str(keywords or ""), user_id),
            )

    def get_stream_alert_defaults(self, user_id: int) -> dict:
        from stream_alert_defaults import parse_stream_alert_defaults

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT stream_alert_defaults FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return parse_stream_alert_defaults("")
        return parse_stream_alert_defaults(row["stream_alert_defaults"])

    def set_stream_alert_defaults(self, user_id: int, defaults: dict) -> None:
        from stream_alert_defaults import dump_stream_alert_defaults

        raw = dump_stream_alert_defaults(defaults)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    stream_alert_defaults = %s
                WHERE user_id = %s
                """,
                (raw, user_id),
            )

    def resync_bound_stream_alert_defaults(self, user_id: int) -> int:
        from db.models import alert_type_from_payload
        from stream_alert_defaults import subscription_update_from_defaults

        defaults = self.get_stream_alert_defaults(user_id)
        subs = [
            s
            for s in self.get_subscriptions_by_owner(user_id)
            if bool(getattr(s, "use_stream_defaults", False))
        ]
        updated = 0
        for sub in subs:
            kind = alert_type_from_payload(
                {
                    "notify_on_live": sub.notify_on_live,
                    "notify_on_end": sub.notify_on_end,
                    "notify_on_category_change": sub.notify_on_category_change,
                    "notify_on_drops": bool(getattr(sub, "notify_on_drops", False)),
                    "category_watch_prefs": sub.category_watch_prefs,
                    "release_watch_prefs": sub.release_watch_prefs,
                    "giveaway_watch_prefs": getattr(sub, "giveaway_watch_prefs", ""),
                    "schedule_reminder_minutes": sub.schedule_reminder_minutes,
                }
            )
            if kind not in ("live", "end", "category", "upcoming"):
                continue
            fields = subscription_update_from_defaults(defaults, alert_type=kind)
            if self.update_subscription(
                sub.id, user_id, mark_sync_edited=False, **fields
            ):
                updated += 1
        return updated

    def get_global_ignore_igdb(self, user_id: int) -> list[dict]:
        from twitch import parse_ignore_igdb_entries

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT global_ignore_igdb FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return []
        return parse_ignore_igdb_entries(row["global_ignore_igdb"])

    def set_global_ignore_igdb(self, user_id: int, entries: list[dict]) -> None:
        from twitch import dump_ignore_igdb_entries

        payload = dump_ignore_igdb_entries(entries)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    global_ignore_igdb = %s
                WHERE user_id = %s
                """,
                (payload, user_id),
            )

    def get_advanced_mode_setting(self, user_id: int) -> bool | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT advanced_mode FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if row is None or row["advanced_mode"] is None:
            return None
        return bool(row["advanced_mode"])

    def set_advanced_mode_setting(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    advanced_mode = %s
                WHERE user_id = %s
                """,
                (1 if enabled else 0, user_id),
            )

    def is_message_draft_enabled(self, user_id: int) -> bool:
        """Progressive sendMessageDraft; default on when unset."""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT message_draft FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if row is None or row["message_draft"] is None:
            return True
        return bool(row["message_draft"])

    def set_message_draft_enabled(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    message_draft = %s
                WHERE user_id = %s
                """,
                (1 if enabled else 0, user_id),
            )

    def get_knockads_last_ad_at(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT knockads_last_ad_at FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if row is None or row["knockads_last_ad_at"] is None:
            return 0
        return int(row["knockads_last_ad_at"] or 0)

    def mark_knockads_ad_sent(self, user_id: int, sent_at: int | None = None) -> None:
        import time as _time

        ts = int(sent_at if sent_at is not None else _time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET knockads_last_ad_at = %s
                WHERE user_id = %s
                """,
                (ts, user_id),
            )

    def list_knockads_daily_candidates(
        self,
        *,
        day_start_unix: int,
        min_interaction_unix: int,
        limit: int = 150,
    ) -> list[int]:
        lim = max(1, min(int(limit), 500))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(bot_blocked, FALSE) = FALSE
                  AND COALESCE(knockads_last_ad_at, 0) < %s
                  AND COALESCE(last_interaction_at, 0) >= %s
                ORDER BY last_interaction_at DESC NULLS LAST
                LIMIT %s
                """,
                (int(day_start_unix), int(min_interaction_unix), lim),
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def ensure_knockads_creative(
        self, fingerprint: str, payload: str
    ) -> dict[str, Any]:
        import time as _time

        fp = str(fingerprint or "").strip()
        now = int(_time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO knockads_creatives
                    (fingerprint, status, payload, created_at)
                VALUES (%s, 'pending', %s, %s)
                ON CONFLICT (fingerprint) DO NOTHING
                RETURNING id, fingerprint, status, payload, notified_at
                """,
                (fp, str(payload), now),
            )
            row = cur.fetchone()
            created = row is not None
            if row is None:
                cur.execute(
                    """
                    SELECT id, fingerprint, status, payload, notified_at
                    FROM knockads_creatives WHERE fingerprint = %s
                    """,
                    (fp,),
                )
                row = cur.fetchone()
        if row is None:
            raise RuntimeError("knockads creative missing after upsert")
        return {
            "id": int(row["id"]),
            "fingerprint": str(row["fingerprint"]),
            "status": str(row["status"]),
            "payload": str(row["payload"]),
            "notified_at": int(row["notified_at"] or 0),
            "created": created,
        }

    def get_knockads_creative(self, creative_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, fingerprint, status, payload, notified_at
                FROM knockads_creatives WHERE id = %s
                """,
                (int(creative_id),),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "fingerprint": str(row["fingerprint"]),
            "status": str(row["status"]),
            "payload": str(row["payload"]),
            "notified_at": int(row["notified_at"] or 0),
        }

    def mark_knockads_creative_notified(
        self, creative_id: int, notified_at: int | None = None
    ) -> None:
        import time as _time

        ts = int(notified_at if notified_at is not None else _time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE knockads_creatives SET notified_at = %s
                WHERE id = %s AND notified_at = 0
                """,
                (ts, int(creative_id)),
            )

    def decide_knockads_creative(
        self, creative_id: int, status: str, decided_by: int
    ) -> str | None:
        import time as _time

        wanted = str(status or "").strip().lower()
        if wanted not in ("approved", "rejected"):
            return None
        now = int(_time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE knockads_creatives
                SET status = %s, decided_at = %s, decided_by = %s
                WHERE id = %s AND status = 'pending'
                RETURNING status
                """,
                (wanted, now, int(decided_by), int(creative_id)),
            )
            row = cur.fetchone()
            if row is not None:
                return str(row["status"])
            cur.execute(
                "SELECT status FROM knockads_creatives WHERE id = %s",
                (int(creative_id),),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return str(row["status"])

    def is_topics_enabled(self, user_id: int) -> bool:
        """Private-chat alert topics; on for new users, opt-in for legacy."""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT topics_enabled FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if row is None or row["topics_enabled"] is None:
            return False
        return bool(row["topics_enabled"])

    def set_topics_enabled(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    topics_enabled = %s
                WHERE user_id = %s
                """,
                (bool(enabled), user_id),
            )

    def is_premium_label_enabled(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT premium_label_enabled FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if row is None:
            return False
        return bool(row["premium_label_enabled"])

    def set_premium_label_enabled(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_label_enabled = %s
                WHERE user_id = %s
                """,
                (bool(enabled), int(user_id)),
            )

    def list_users_with_premium_label_enabled(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(premium_label_enabled, FALSE) = TRUE
                """
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def get_user_topic_thread(self, user_id: int, topic_key: str) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT message_thread_id FROM user_topic_threads
                WHERE user_id = %s AND topic_key = %s
                """,
                (user_id, topic_key),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return int(row["message_thread_id"])

    def set_user_topic_thread(
        self, user_id: int, topic_key: str, message_thread_id: int
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO user_topic_threads (user_id, topic_key, message_thread_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id, topic_key) DO UPDATE SET
                    message_thread_id = EXCLUDED.message_thread_id
                """,
                (user_id, topic_key, int(message_thread_id)),
            )

    def clear_user_topic_thread(self, user_id: int, topic_key: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                DELETE FROM user_topic_threads
                WHERE user_id = %s AND topic_key = %s
                """,
                (user_id, topic_key),
            )

    def clear_user_topic_threads(self, user_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM user_topic_threads WHERE user_id = %s",
                (user_id,),
            )

    def note_dm_topic_user_message(
        self,
        chat_id: int,
        thread_id: int,
        message_id: int,
        *,
        cap: int = 40,
    ) -> None:
        """Persist a user message id left in a private alert topic."""
        now = datetime.now(timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO dm_topic_user_messages
                    (chat_id, thread_id, message_id, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (chat_id, thread_id, message_id) DO NOTHING
                """,
                (int(chat_id), int(thread_id), int(message_id), now),
            )
            if cap > 0:
                cur.execute(
                    """
                    SELECT message_id FROM dm_topic_user_messages
                    WHERE chat_id = %s AND thread_id = %s
                    ORDER BY created_at ASC, message_id ASC
                    """,
                    (int(chat_id), int(thread_id)),
                )
                rows = cur.fetchall()
                excess = len(rows) - int(cap)
                if excess > 0:
                    for row in rows[:excess]:
                        cur.execute(
                            """
                            DELETE FROM dm_topic_user_messages
                            WHERE chat_id = %s AND thread_id = %s
                              AND message_id = %s
                            """,
                            (
                                int(chat_id),
                                int(thread_id),
                                int(row["message_id"]),
                            ),
                        )

    def list_dm_topic_user_messages(
        self, chat_id: int, thread_id: int
    ) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT message_id FROM dm_topic_user_messages
                WHERE chat_id = %s AND thread_id = %s
                ORDER BY created_at ASC, message_id ASC
                """,
                (int(chat_id), int(thread_id)),
            )
            rows = cur.fetchall()
        return [int(r["message_id"]) for r in rows]

    def remove_dm_topic_user_message(
        self, chat_id: int, thread_id: int, message_id: int
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                DELETE FROM dm_topic_user_messages
                WHERE chat_id = %s AND thread_id = %s AND message_id = %s
                """,
                (int(chat_id), int(thread_id), int(message_id)),
            )

    def list_due_dm_topic_user_messages(
        self, older_than: datetime
    ) -> list[tuple[int, int, int]]:
        cutoff = older_than.astimezone(timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT chat_id, thread_id, message_id
                FROM dm_topic_user_messages
                WHERE created_at <= %s
                ORDER BY created_at ASC, message_id ASC
                """,
                (cutoff,),
            )
            rows = cur.fetchall()
        return [
            (int(r["chat_id"]), int(r["thread_id"]), int(r["message_id"]))
            for r in rows
        ]

    def clear_dm_topic_user_messages(self) -> None:
        """Test helper — wipe all stashed private alert-topic user messages."""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("DELETE FROM dm_topic_user_messages")

    def get_streamer_topic(
        self, user_id: int, twitch_user_id: str
    ) -> dict | None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, twitch_user_id, twitch_login, message_thread_id,
                       enabled, icon_emoji, icon_custom_emoji_id
                FROM user_streamer_topics
                WHERE user_id = %s AND twitch_user_id = %s
                """,
                (user_id, tid),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return dict(row)

    def list_streamer_topics(self, user_id: int) -> list[dict]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, twitch_user_id, twitch_login, message_thread_id,
                       enabled, icon_emoji, icon_custom_emoji_id
                FROM user_streamer_topics
                WHERE user_id = %s
                ORDER BY twitch_login, twitch_user_id
                """,
                (user_id,),
            )
            rows = cur.fetchall()
        return [dict(row) for row in rows]

    def upsert_streamer_topic(
        self,
        user_id: int,
        twitch_user_id: str,
        *,
        twitch_login: str = "",
        message_thread_id: int | None = None,
        enabled: bool | None = None,
        icon_emoji: str | None = None,
        icon_custom_emoji_id: str | None = None,
    ) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        existing = self.get_streamer_topic(user_id, tid)
        login = (
            str(twitch_login or "").strip().lower()
            or (str(existing.get("twitch_login") or "") if existing else "")
        )
        thread = message_thread_id
        if thread is None and existing and existing.get("message_thread_id") is not None:
            thread = int(existing["message_thread_id"])
        en = bool(enabled) if enabled is not None else (
            bool(existing["enabled"]) if existing else True
        )
        emoji = (
            str(icon_emoji)
            if icon_emoji is not None
            else (str(existing.get("icon_emoji") or "") if existing else "")
        )
        custom = (
            str(icon_custom_emoji_id)
            if icon_custom_emoji_id is not None
            else (
                str(existing.get("icon_custom_emoji_id") or "") if existing else ""
            )
        )
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO user_streamer_topics (
                    user_id, twitch_user_id, twitch_login, message_thread_id,
                    enabled, icon_emoji, icon_custom_emoji_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, twitch_user_id) DO UPDATE SET
                    twitch_login = EXCLUDED.twitch_login,
                    message_thread_id = EXCLUDED.message_thread_id,
                    enabled = EXCLUDED.enabled,
                    icon_emoji = EXCLUDED.icon_emoji,
                    icon_custom_emoji_id = EXCLUDED.icon_custom_emoji_id
                """,
                (user_id, tid, login, thread, en, emoji, custom),
            )

    def set_streamer_topic_enabled(
        self, user_id: int, twitch_user_id: str, enabled: bool
    ) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        existing = self.get_streamer_topic(user_id, tid)
        if existing is None:
            self.upsert_streamer_topic(
                user_id, tid, enabled=enabled
            )
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE user_streamer_topics
                SET enabled = %s
                WHERE user_id = %s AND twitch_user_id = %s
                """,
                (bool(enabled), user_id, tid),
            )

    def clear_streamer_topic_thread(
        self, user_id: int, twitch_user_id: str
    ) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE user_streamer_topics
                SET message_thread_id = NULL, enabled = FALSE
                WHERE user_id = %s AND twitch_user_id = %s
                """,
                (user_id, tid),
            )

    def delete_streamer_topic(self, user_id: int, twitch_user_id: str) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                DELETE FROM user_streamer_topics
                WHERE user_id = %s AND twitch_user_id = %s
                """,
                (user_id, tid),
            )

    def count_enabled_streamer_topics(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM user_streamer_topics
                WHERE user_id = %s AND enabled IS TRUE
                  AND message_thread_id IS NOT NULL
                """,
                (user_id,),
            )
            row = cur.fetchone()
        return int(row["n"] if row else 0)

    def owner_has_advanced_subscription_options(self, owner_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 AS ok FROM subscriptions
                WHERE owner_id = %s
                  AND (
                    TRIM(COALESCE(ignore_keywords, '')) != ''
                    OR COALESCE(use_global_ignore, FALSE)
                    OR COALESCE(delay_minutes, 0) > 0
                    OR COALESCE(suppress_repeat_minutes, 0) > 0
                    OR COALESCE(delete_previous, FALSE)
                    OR COALESCE(pin_message, FALSE)
                  )
                LIMIT 1
                """,
                (owner_id,),
            )
            row = cur.fetchone()
        return row is not None

    def get_saved_schedule(self, user_id: int) -> tuple[int | None, int | None]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT saved_schedule_hour, saved_schedule_minute FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return None, None
        return row["saved_schedule_hour"], row["saved_schedule_minute"]

    def set_saved_schedule(self, user_id: int, hour: int, minute: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    saved_schedule_hour = %s,
                    saved_schedule_minute = %s
                WHERE user_id = %s
                """,
                (hour, minute, user_id),
            )

    def get_schedule_utc_offset_minutes(self, user_id: int) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT schedule_utc_offset_minutes FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or row["schedule_utc_offset_minutes"] is None:
            return None
        return int(row["schedule_utc_offset_minutes"])

    def set_schedule_utc_offset_minutes(self, user_id: int, offset_minutes: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    schedule_utc_offset_minutes = %s
                WHERE user_id = %s
                """,
                (int(offset_minutes), user_id),
            )

    def set_vacation_auto_exit_at(self, user_id: int, exit_at: str | None) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    vacation_auto_exit_at = %s
                WHERE user_id = %s
                """,
                (exit_at, user_id),
            )

    def get_vacation_auto_exit_at(self, user_id: int) -> str | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT vacation_auto_exit_at FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        val = row["vacation_auto_exit_at"]
        return str(val) if val else None

    def set_vacation_ends_at(self, user_id: int, ends_at: str | None) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    vacation_ends_at = %s
                WHERE user_id = %s
                """,
                (ends_at, user_id),
            )

    def get_vacation_ends_at(self, user_id: int) -> str | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT vacation_ends_at FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        val = row["vacation_ends_at"]
        return str(val) if val else None

    def set_schedule_twitch_user_id(self, user_id: int, twitch_user_id: str | None) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    schedule_twitch_user_id = %s
                WHERE user_id = %s
                """,
                ((twitch_user_id or "").strip(), user_id),
            )

    def get_schedule_twitch_user_id(self, user_id: int) -> str:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT schedule_twitch_user_id FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return ""
        return str(row["schedule_twitch_user_id"] or "").strip()

    def get_due_vacation_auto_exits(self, now_iso: str) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE vacation_auto_exit_at IS NOT NULL
                  AND vacation_auto_exit_at != ''
                  AND vacation_auto_exit_at <= %s
                """,
                (now_iso,),
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def has_any_vacation_auto_exit(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM users
                WHERE vacation_auto_exit_at IS NOT NULL
                  AND vacation_auto_exit_at != ''
                LIMIT 1
                """
            )
            return cur.fetchone() is not None

    def set_deferred_schedule_publish(
        self, user_id: int, payload: dict, at_iso: str
    ) -> None:
        blob = json.dumps(payload if isinstance(payload, dict) else {}, ensure_ascii=False)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    deferred_schedule_publish_json = %s,
                    deferred_schedule_at = %s
                WHERE user_id = %s
                """,
                (blob, str(at_iso or ""), user_id),
            )

    def clear_deferred_schedule_publish(self, user_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    deferred_schedule_publish_json = '',
                    deferred_schedule_at = NULL
                WHERE user_id = %s
                """,
                (user_id,),
            )

    def get_deferred_schedule_publish(
        self, user_id: int
    ) -> tuple[dict, str] | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT deferred_schedule_publish_json, deferred_schedule_at
                FROM users WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        at = str(row["deferred_schedule_at"] or "").strip()
        blob = row["deferred_schedule_publish_json"] or ""
        if not at or not blob:
            return None
        try:
            payload = json.loads(blob)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        return payload, at

    def list_deferred_schedule_publishes(self) -> list[tuple[int, str]]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, deferred_schedule_at FROM users
                WHERE deferred_schedule_at IS NOT NULL
                  AND deferred_schedule_at != ''
                  AND deferred_schedule_publish_json IS NOT NULL
                  AND deferred_schedule_publish_json != ''
                """
            )
            rows = cur.fetchall()
        return [(int(r["user_id"]), str(r["deferred_schedule_at"])) for r in rows]

    def get_due_deferred_schedule_publishes(
        self, now_iso: str
    ) -> list[tuple[int, dict]]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, deferred_schedule_publish_json FROM users
                WHERE deferred_schedule_at IS NOT NULL
                  AND deferred_schedule_at != ''
                  AND deferred_schedule_at <= %s
                  AND deferred_schedule_publish_json IS NOT NULL
                  AND deferred_schedule_publish_json != ''
                """,
                (now_iso,),
            )
            rows = cur.fetchall()
        out: list[tuple[int, dict]] = []
        for row in rows:
            try:
                payload = json.loads(row["deferred_schedule_publish_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            if isinstance(payload, dict):
                out.append((int(row["user_id"]), payload))
        return out

    def has_any_deferred_schedule_publish(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM users
                WHERE deferred_schedule_at IS NOT NULL
                  AND deferred_schedule_at != ''
                  AND deferred_schedule_publish_json IS NOT NULL
                  AND deferred_schedule_publish_json != ''
                LIMIT 1
                """
            )
            return cur.fetchone() is not None

    def get_schedule_utc_offsets_for_users(
        self, user_ids: list[int]
    ) -> dict[int, int | None]:
        if not user_ids:
            return {}
        unique = list(dict.fromkeys(int(uid) for uid in user_ids))
        out: dict[int, int | None] = {uid: None for uid in unique}
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, schedule_utc_offset_minutes
                FROM users WHERE user_id = ANY(%s)
                """,
                (unique,),
            )
            rows = cur.fetchall()
        for row in rows:
            val = row["schedule_utc_offset_minutes"]
            out[int(row["user_id"])] = int(val) if val is not None else None
        return out

    def record_broadcast_offset_sent(
        self, broadcast_id: int, utc_offset_minutes: int, sent: int
    ) -> None:
        off = int(utc_offset_minutes)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT sent_utc_offsets, sent_count
                FROM scheduled_broadcasts
                WHERE id = %s AND sent_at IS NULL
                """,
                (broadcast_id,),
            )
            row = cur.fetchone()
            if not row:
                return
            parts = [
                p.strip()
                for p in str(row["sent_utc_offsets"] or "").split(",")
                if p.strip()
            ]
            token = str(off)
            if token not in parts:
                parts.append(token)
            cur.execute(
                """
                UPDATE scheduled_broadcasts
                SET sent_utc_offsets = %s,
                    sent_count = COALESCE(sent_count, 0) + %s
                WHERE id = %s
                """,
                (",".join(parts), int(sent), broadcast_id),
            )

    def get_broadcast_sent_offsets(self, broadcast_id: int) -> set[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT sent_utc_offsets FROM scheduled_broadcasts WHERE id = %s",
                (broadcast_id,),
            )
            row = cur.fetchone()
        if not row:
            return set()
        out: set[int] = set()
        for part in str(row["sent_utc_offsets"] or "").split(","):
            part = part.strip()
            if part:
                out.add(int(part))
        return out

    def reset_broadcast_send_progress(self, broadcast_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE scheduled_broadcasts
                SET sent_utc_offsets = '', sent_count = 0
                WHERE id = %s AND sent_at IS NULL
                """,
                (broadcast_id,),
            )

    def get_broadcast_sent_count(self, broadcast_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT sent_count FROM scheduled_broadcasts WHERE id = %s",
                (broadcast_id,),
            )
            row = cur.fetchone()
        if not row:
            return 0
        return int(row["sent_count"] or 0)

    def get_watch_prefs(self, user_id: int) -> WatchPrefs | None:
        filters = self.get_watch_filters(user_id)
        return filters[0].prefs if filters else None

    def set_watch_prefs(self, user_id: int, prefs: WatchPrefs) -> None:
        self.add_watch_filter(user_id, prefs)

    def clear_watch_prefs(self, user_id: int) -> None:
        self.set_watch_filters(user_id, [])

    def get_watch_filters(self, user_id: int) -> list[WatchFilter]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT watch_prefs FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return []
        return parse_watch_filters(row["watch_prefs"])

    def set_watch_filters(self, user_id: int, filters: list[WatchFilter]) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    watch_prefs = %s
                WHERE user_id = %s
                """,
                (dump_watch_filters(filters), user_id),
            )

    def add_watch_filter(
        self, user_id: int, prefs: WatchPrefs, *, name: str | None = None
    ) -> WatchFilter:
        filters = self.get_watch_filters(user_id)
        filt = WatchFilter(
            id=secrets.token_hex(4),
            name=(name or watch_filter_auto_name(prefs))[:60],
            prefs=prefs,
        )
        filters.append(filt)
        if len(filters) > WATCH_MAX_FILTERS:
            filters = filters[-WATCH_MAX_FILTERS:]
        self.set_watch_filters(user_id, filters)
        return filt

    def delete_watch_filter(self, user_id: int, filter_id: str) -> bool:
        filters = self.get_watch_filters(user_id)
        kept = [f for f in filters if f.id != filter_id]
        if len(kept) == len(filters):
            return False
        self.set_watch_filters(user_id, kept)
        return True

    def count_enabled_subscriptions(self, owner_id: int, *, demo: bool = False) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM subscriptions
                WHERE owner_id = %s AND enabled = TRUE AND is_demo = %s
                """,
                (owner_id, bool(demo)),
            )
            return int(cur.fetchone()["c"])

    def delete_demo_subscriptions(self, owner_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT id FROM subscriptions WHERE owner_id = %s AND is_demo = TRUE",
                (owner_id,),
            )
            ids = [int(r["id"]) for r in cur.fetchall()]
            if ids:
                cur.execute(
                    "DELETE FROM alert_share_tokens WHERE source_sub_id = ANY(%s)",
                    (ids,),
                )
                cur.execute(
                    "DELETE FROM alert_history WHERE subscription_id = ANY(%s)",
                    (ids,),
                )
                cur.execute(
                    "DELETE FROM alert_delivery_log WHERE subscription_id = ANY(%s)",
                    (ids,),
                )
            cur.execute(
                "DELETE FROM deleted_subscriptions_cart WHERE owner_id = %s AND is_demo = TRUE",
                (owner_id,),
            )
            cur.execute(
                "DELETE FROM subscriptions WHERE owner_id = %s AND is_demo = TRUE",
                (owner_id,),
            )
            return int(cur.rowcount)

    def get_premium_status(self, user_id: int):
        from premium import PremiumStatus, parse_premium_features_blob

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT premium_permanent, premium_stars_until, premium_stars_charge_id,
                       premium_stars_canceled, premium_twitch_active, premium_twitch_user_id,
                       COALESCE(premium_trial_until, 0) AS premium_trial_until,
                       COALESCE(premium_trial_used, FALSE) AS premium_trial_used,
                       COALESCE(premium_features, '') AS premium_features,
                       COALESCE(premium_stars_grace_until, 0) AS premium_stars_grace_until
                FROM users WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return PremiumStatus(False, 0, "", False, False, "")
        features, charges, canceled = parse_premium_features_blob(
            row["premium_features"] or ""
        )
        return PremiumStatus(
            permanent=bool(row["premium_permanent"]),
            stars_until=int(row["premium_stars_until"] or 0),
            stars_charge_id=row["premium_stars_charge_id"] or "",
            stars_canceled=bool(row["premium_stars_canceled"]),
            twitch_active=bool(row["premium_twitch_active"]),
            twitch_user_id=row["premium_twitch_user_id"] or "",
            trial_until=int(row["premium_trial_until"] or 0),
            trial_used=bool(row["premium_trial_used"]),
            features=features,
            feature_charges=charges,
            feature_canceled=canceled,
            stars_grace_until=int(row["premium_stars_grace_until"] or 0),
        )

    def set_premium_stars(
        self,
        user_id: int,
        *,
        charge_id: str,
        until_unix: int,
        canceled: bool,
        touch_paid_at: bool = True,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if touch_paid_at:
                cur.execute(
                    """
                    UPDATE users SET
                        premium_stars_charge_id = %s,
                        premium_stars_until = %s,
                        premium_stars_canceled = %s,
                        premium_stars_paid_at = NOW()
                    WHERE user_id = %s
                    """,
                    (charge_id, int(until_unix), bool(canceled), user_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE users SET
                        premium_stars_charge_id = %s,
                        premium_stars_until = %s,
                        premium_stars_canceled = %s
                    WHERE user_id = %s
                    """,
                    (charge_id, int(until_unix), bool(canceled), user_id),
                )

    def set_premium_stars_canceled(self, user_id: int, canceled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_stars_canceled = %s
                WHERE user_id = %s
                """,
                (bool(canceled), user_id),
            )

    def set_premium_permanent(self, user_id: int, permanent: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_permanent = %s
                WHERE user_id = %s
                """,
                (bool(permanent), user_id),
            )

    def clear_premium(self, user_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_permanent = FALSE,
                    premium_stars_charge_id = '',
                    premium_stars_until = 0,
                    premium_stars_canceled = TRUE,
                    premium_stars_grace_until = 0,
                    premium_stars_pay_reminded_until = 0,
                    premium_feat_pay_reminded = '{}',
                    premium_trial_until = 0,
                    premium_features = '',
                    premium_twitch_active = FALSE,
                    premium_twitch_user_id = '',
                    premium_twitch_refresh = '',
                    premium_twitch_checked_at = NULL
                WHERE user_id = %s
                """,
                (user_id,),
            )

    def set_premium_trial(
        self, user_id: int, *, until_unix: int, used: bool = True
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_trial_until = %s,
                    premium_trial_used = %s
                WHERE user_id = %s
                """,
                (int(until_unix), bool(used), user_id),
            )

    def expire_premium_trial(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET premium_trial_until = 0
                WHERE user_id = %s
                """,
                (user_id,),
            )
            cur.execute(
                """
                UPDATE subscriptions
                SET enabled = FALSE, trial_paused = TRUE
                WHERE owner_id = %s AND enabled = TRUE AND COALESCE(is_demo, FALSE) = FALSE
                """,
                (user_id,),
            )
            return int(cur.rowcount)

    def extend_premium_features(
        self,
        user_id: int,
        feature_ids: list[str],
        *,
        until_unix: int,
        charge_id: str = "",
    ) -> None:
        from premium import dump_premium_features_blob

        st = self.get_premium_status(user_id)
        features = dict(st.features)
        charges = dict(st.feature_charges)
        canceled = dict(st.feature_canceled)
        until = int(until_unix)
        for fid in feature_ids:
            features[fid] = max(int(features.get(fid) or 0), until)
            if charge_id:
                charges[fid] = charge_id
            canceled.pop(fid, None)
        raw = dump_premium_features_blob(features, charges, canceled)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_features = %s,
                    premium_stars_paid_at = NOW()
                WHERE user_id = %s
                """,
                (raw, user_id),
            )

    def clear_premium_feature(self, user_id: int, feature_id: str) -> None:
        from premium import dump_premium_features_blob

        st = self.get_premium_status(user_id)
        features = dict(st.features)
        charges = dict(st.feature_charges)
        canceled = dict(st.feature_canceled)
        features.pop(feature_id, None)
        charges.pop(feature_id, None)
        canceled.pop(feature_id, None)
        raw = dump_premium_features_blob(features, charges, canceled)
        reminded = self.get_premium_feat_pay_reminded(user_id)
        if feature_id in reminded:
            del reminded[feature_id]
            self.set_premium_feat_pay_reminded(user_id, reminded)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_features = %s
                WHERE user_id = %s
                """,
                (raw, user_id),
            )

    def set_premium_feature_canceled(self, user_id: int, feature_id: str) -> None:
        from premium import dump_premium_features_blob

        st = self.get_premium_status(user_id)
        if not st.feature_active(feature_id):
            return
        features = dict(st.features)
        charges = dict(st.feature_charges)
        canceled = dict(st.feature_canceled)
        canceled[feature_id] = True
        raw = dump_premium_features_blob(features, charges, canceled)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_features = %s
                WHERE user_id = %s
                """,
                (raw, user_id),
            )

    def set_premium_twitch(
        self,
        user_id: int,
        *,
        active: bool,
        twitch_user_id: str | None = None,
        refresh_token: str | None = None,
    ) -> None:
        from datetime import datetime, timezone

        from token_crypto import encrypt_secret

        checked = datetime.now(timezone.utc)
        enc = encrypt_secret(refresh_token) if refresh_token else None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT premium_twitch_user_id, premium_twitch_refresh FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
            uid = twitch_user_id if twitch_user_id is not None else (
                (row["premium_twitch_user_id"] if row else "") or ""
            )
            ref = enc if enc is not None else ((row["premium_twitch_refresh"] if row else "") or "")
            cur.execute(
                """
                UPDATE users SET
                    premium_twitch_active = %s,
                    premium_twitch_user_id = %s,
                    premium_twitch_refresh = %s,
                    premium_twitch_checked_at = %s
                WHERE user_id = %s
                """,
                (bool(active), uid, ref, checked, user_id),
            )

    def set_premium_twitch_refresh(self, user_id: int, refresh_token: str) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_twitch_refresh = %s
                WHERE user_id = %s
                """,
                (enc, user_id),
            )

    def get_premium_twitch_refresh(self, user_id: int) -> str | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT premium_twitch_refresh FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or not row["premium_twitch_refresh"]:
            return None
        plain = try_decrypt_secret(row["premium_twitch_refresh"])
        if plain is None:
            self.set_premium_twitch_refresh(user_id, "")
            self.set_premium_twitch_needs_reauth(user_id, True)
            return None
        return plain or None

    def set_premium_twitch_needs_reauth(self, user_id: int, needs: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_twitch_needs_reauth = %s
                WHERE user_id = %s
                """,
                (bool(needs), user_id),
            )

    def get_premium_twitch_needs_reauth(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT premium_twitch_needs_reauth FROM users WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return False
        try:
            return bool(row["premium_twitch_needs_reauth"])
        except (KeyError, IndexError, TypeError):
            return False

    def get_premium_twitch_grace_until(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT premium_twitch_grace_until FROM users WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return 0
        try:
            return int(row["premium_twitch_grace_until"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return 0

    def set_premium_twitch_grace_until(self, user_id: int, until_unix: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET premium_twitch_grace_until = %s WHERE user_id = %s
                """,
                (max(0, int(until_unix)), user_id),
            )

    def get_premium_stars_grace_until(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT premium_stars_grace_until FROM users WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return 0
        try:
            return int(row["premium_stars_grace_until"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return 0

    def set_premium_stars_grace_until(self, user_id: int, until_unix: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET premium_stars_grace_until = %s WHERE user_id = %s
                """,
                (max(0, int(until_unix)), user_id),
            )

    def get_premium_stars_pay_reminded_until(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT premium_stars_pay_reminded_until FROM users WHERE user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return 0
        try:
            return int(row["premium_stars_pay_reminded_until"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return 0

    def set_premium_stars_pay_reminded_until(self, user_id: int, until_unix: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET premium_stars_pay_reminded_until = %s WHERE user_id = %s
                """,
                (max(0, int(until_unix)), user_id),
            )

    def get_premium_feat_pay_reminded(self, user_id: int) -> dict[str, int]:
        import json

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT premium_feat_pay_reminded FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return {}
        try:
            raw = row["premium_feat_pay_reminded"]
        except (KeyError, IndexError, TypeError):
            raw = "{}"
        try:
            data = json.loads(raw or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, int] = {}
        for key, val in data.items():
            try:
                out[str(key)] = int(val or 0)
            except (TypeError, ValueError):
                continue
        return out

    def set_premium_feat_pay_reminded(
        self, user_id: int, reminded: dict[str, int]
    ) -> None:
        import json

        clean = {
            str(k): int(v)
            for k, v in (reminded or {}).items()
            if str(k) and int(v or 0) > 0
        }
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET premium_feat_pay_reminded = %s WHERE user_id = %s
                """,
                (json.dumps(clean, ensure_ascii=False), user_id),
            )

    def get_premium_trial_offer_sent(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT premium_trial_offer_sent FROM users WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return False
        try:
            return bool(row["premium_trial_offer_sent"])
        except (KeyError, IndexError, TypeError):
            return False

    def set_premium_trial_offer_sent(self, user_id: int, sent: bool = True) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET premium_trial_offer_sent = %s WHERE user_id = %s
                """,
                (bool(sent), user_id),
            )

    def set_premium_pay_started(
        self, user_id: int, *, kind: str, at_unix: int
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_pay_started_at = %s,
                    premium_pay_started_kind = %s,
                    premium_pay_abandon_reminded = FALSE
                WHERE user_id = %s
                """,
                (max(0, int(at_unix)), str(kind or "")[:64], user_id),
            )

    def clear_premium_pay_started(self, user_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    premium_pay_started_at = 0,
                    premium_pay_started_kind = '',
                    premium_pay_abandon_reminded = FALSE
                WHERE user_id = %s
                """,
                (user_id,),
            )

    def claim_premium_pay_abandon_reminders(
        self, *, now_unix: int | None = None, after_seconds: int = 86400
    ) -> list[tuple[int, str]]:
        import time

        now = int(time.time() if now_unix is None else now_unix)
        cutoff = now - max(0, int(after_seconds))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, COALESCE(premium_pay_started_kind, '') AS kind
                FROM users
                WHERE COALESCE(premium_pay_started_at, 0) > 0
                  AND COALESCE(premium_pay_started_at, 0) <= %s
                  AND COALESCE(premium_pay_abandon_reminded, FALSE) = FALSE
                  AND COALESCE(bot_blocked, FALSE) = FALSE
                ORDER BY user_id
                """,
                (cutoff,),
            )
            rows = cur.fetchall()
            out: list[tuple[int, str]] = []
            for row in rows:
                uid = int(row["user_id"])
                kind = str(row["kind"] or "")
                cur.execute(
                    """
                    UPDATE users SET premium_pay_abandon_reminded = TRUE
                    WHERE user_id = %s
                      AND COALESCE(premium_pay_abandon_reminded, FALSE) = FALSE
                    """,
                    (uid,),
                )
                out.append((uid, kind))
            return out

    def list_users_with_premium_features(self) -> list[tuple[int, str]]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, COALESCE(premium_features, '') AS premium_features
                FROM users
                WHERE COALESCE(premium_features, '') NOT IN ('', '{}')
                """
            )
            rows = cur.fetchall()
        return [(int(r["user_id"]), str(r["premium_features"] or "")) for r in rows]

    def list_channel_pay_reminder_candidates(
        self, *, now_unix: int | None = None, within_seconds: int = 86400
    ) -> list[tuple[int, str, str, int, bool]]:
        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        horizon = now + max(0, int(within_seconds))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_telegram_id, twitch_user_id, twitch_login,
                       until_unix, canceled
                FROM premium_channels
                WHERE until_unix > %s
                  AND until_unix <= %s
                  AND COALESCE(pay_reminded_until, 0) != until_unix
                ORDER BY until_unix, owner_telegram_id
                """,
                (now, horizon),
            )
            rows = cur.fetchall()
        return [
            (
                int(r["owner_telegram_id"]),
                str(r["twitch_user_id"]),
                str(r["twitch_login"] or ""),
                int(r["until_unix"] or 0),
                bool(r["canceled"]),
            )
            for r in rows
        ]

    def set_premium_channel_pay_reminded_until(
        self, twitch_user_id: str, until_unix: int
    ) -> None:
        uid = str(twitch_user_id or "").strip()
        if not uid:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE premium_channels
                SET pay_reminded_until = %s
                WHERE twitch_user_id = %s
                """,
                (int(until_unix or 0), uid),
            )

    def list_stars_pay_reminder_candidates(
        self, *, now_unix: int | None = None, within_seconds: int = 86400
    ) -> list[tuple[int, int]]:
        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        horizon = now + max(0, int(within_seconds))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, COALESCE(premium_stars_until, 0) AS premium_stars_until
                FROM users
                WHERE COALESCE(premium_permanent, FALSE) = FALSE
                  AND COALESCE(premium_stars_until, 0) > %s
                  AND COALESCE(premium_stars_until, 0) <= %s
                  AND COALESCE(premium_stars_pay_reminded_until, 0)
                      != COALESCE(premium_stars_until, 0)
                ORDER BY premium_stars_until, user_id
                """,
                (now, horizon),
            )
            rows = cur.fetchall()
        return [(int(r["user_id"]), int(r["premium_stars_until"])) for r in rows]

    def list_expired_stars_user_ids(self, *, now_unix: int | None = None) -> list[int]:
        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(premium_permanent, FALSE) = FALSE
                  AND (
                    (
                      COALESCE(premium_stars_until, 0) > 0
                      AND COALESCE(premium_stars_until, 0) <= %s
                    )
                    OR (
                      COALESCE(premium_stars_grace_until, 0) > 0
                      AND COALESCE(premium_stars_grace_until, 0) <= %s
                    )
                  )
                ORDER BY user_id
                """,
                (now, now),
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def list_premium_twitch_user_ids(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(premium_twitch_refresh, '') != ''
                   OR COALESCE(premium_twitch_active, FALSE) = TRUE
                """
            )
            rows = cur.fetchall()
        return [int(r["user_id"]) for r in rows]

    def add_scheduled_broadcast(
        self,
        msg_type: str,
        text: str,
        scheduled_at: str,
        created_by: int,
        recipient_ids: str = "",
        *,
        pin_message: bool = False,
    ) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO scheduled_broadcasts
                    (msg_type, text, scheduled_at, created_by, recipient_ids,
                     pin_message)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    msg_type,
                    text,
                    scheduled_at,
                    created_by,
                    recipient_ids or "",
                    bool(pin_message),
                ),
            )
            row = cur.fetchone()
            return int(row["id"])

    def get_unsent_scheduled_broadcasts(self) -> list[ScheduledBroadcast]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, FALSE) AS pin_message
                FROM scheduled_broadcasts
                WHERE sent_at IS NULL
                ORDER BY scheduled_at
                """
            )
            rows = cur.fetchall()
        return [_scheduled_broadcast_from_row(r) for r in rows]

    def get_pending_scheduled_broadcasts(self) -> list[ScheduledBroadcast]:
        now = datetime.now(timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, FALSE) AS pin_message
                FROM scheduled_broadcasts
                WHERE sent_at IS NULL AND scheduled_at <= %s
                ORDER BY scheduled_at
                """,
                (now,),
            )
            rows = cur.fetchall()
        return [_scheduled_broadcast_from_row(r) for r in rows]

    def get_scheduled_broadcast(self, broadcast_id: int) -> ScheduledBroadcast | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, FALSE) AS pin_message
                FROM scheduled_broadcasts
                WHERE id = %s AND sent_at IS NULL
                """,
                (broadcast_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return _scheduled_broadcast_from_row(row)

    def update_scheduled_broadcast(self, broadcast_id: int, **fields: object) -> bool:
        allowed = {"text", "scheduled_at", "pin_message"}
        updates: list[str] = []
        values: list[object] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key} = %s")
            values.append(value)
        if not updates:
            return self.get_scheduled_broadcast(broadcast_id) is not None
        values.append(broadcast_id)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"UPDATE scheduled_broadcasts SET {', '.join(updates)} "
                "WHERE id = %s AND sent_at IS NULL",
                values,
            )
            updated = cur.rowcount > 0
        return updated

    def delete_scheduled_broadcast(self, broadcast_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM scheduled_broadcasts WHERE id = %s AND sent_at IS NULL",
                (broadcast_id,),
            )
            deleted = cur.rowcount > 0
        return deleted

    def mark_scheduled_broadcast_sent(self, broadcast_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE scheduled_broadcasts SET sent_at = NOW() WHERE id = %s",
                (broadcast_id,),
            )

    def get_sent_broadcasts(self, *, retention_days: int = 30) -> list[ScheduledBroadcast]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, FALSE) AS pin_message,
                       sent_at
                FROM scheduled_broadcasts
                WHERE sent_at IS NOT NULL
                  AND sent_at >= NOW() - make_interval(days => %s)
                ORDER BY sent_at ASC
                """,
                (int(retention_days),),
            )
            rows = cur.fetchall()
        return [_scheduled_broadcast_from_row(r) for r in rows]

    def purge_old_sent_broadcasts(self, *, retention_days: int = 30) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                DELETE FROM scheduled_broadcasts
                WHERE sent_at IS NOT NULL
                  AND sent_at < NOW() - make_interval(days => %s)
                """,
                (int(retention_days),),
            )
            deleted = int(cur.rowcount)
        return deleted

    def purge_stale_log_tables(self) -> dict[str, int]:
        from config import (
            AI_SUBSCRIPTION_LOG_DAYS,
            ALERT_DELIVERY_LOG_DAYS,
            CHAT_SEND_DAILY_RETENTION_DAYS,
            DROP_SEEN_RETENTION_DAYS,
            FOLLOW_MONITOR_EVENTS_RETENTION_DAYS,
        )
        from premium import ALERT_HISTORY_PREMIUM_DAYS, DELETED_SUBSCRIPTIONS_CART_MAX_DAYS

        removed: dict[str, int] = {}
        with self._conn() as conn:
            cur = self._cursor(conn)

            cur.execute(
                """
                DELETE FROM alert_history
                WHERE sent_at < NOW() - make_interval(days => %s)
                """,
                (int(ALERT_HISTORY_PREMIUM_DAYS),),
            )
            removed["alert_history"] = int(cur.rowcount or 0)

            cur.execute(
                """
                DELETE FROM alert_delivery_log
                WHERE sent_at < NOW() - make_interval(days => %s)
                """,
                (int(ALERT_DELIVERY_LOG_DAYS),),
            )
            removed["alert_delivery_log"] = int(cur.rowcount or 0)

            cur.execute(
                """
                DELETE FROM ai_subscription_log
                WHERE created_at < NOW() - make_interval(days => %s)
                """,
                (int(AI_SUBSCRIPTION_LOG_DAYS),),
            )
            removed["ai_subscription_log"] = int(cur.rowcount or 0)

            cur.execute(
                """
                DELETE FROM deleted_subscriptions_cart
                WHERE deleted_at < NOW() - make_interval(days => %s)
                """,
                (int(DELETED_SUBSCRIPTIONS_CART_MAX_DAYS),),
            )
            removed["deleted_subscriptions_cart"] = int(cur.rowcount or 0)

            cur.execute(
                """
                DELETE FROM follow_monitor_events
                WHERE detected_at < NOW() - make_interval(days => %s)
                """,
                (int(FOLLOW_MONITOR_EVENTS_RETENTION_DAYS),),
            )
            removed["follow_monitor_events"] = int(cur.rowcount or 0)

            for table in (
                "drop_campaign_seen",
                "drop_claim_seen",
                "drop_stream_seen",
            ):
                cur.execute(
                    f"""
                    DELETE FROM {table}
                    WHERE first_seen_at < NOW() - make_interval(days => %s)
                    """,
                    (int(DROP_SEEN_RETENTION_DAYS),),
                )
                removed[table] = int(cur.rowcount or 0)

            # day is ISO date text YYYY-MM-DD (UTC calendar day, same as sqlite)
            day_cutoff = (
                datetime.now(timezone.utc)
                - timedelta(days=int(CHAT_SEND_DAILY_RETENTION_DAYS))
            ).date().isoformat()
            cur.execute(
                "DELETE FROM chat_send_daily WHERE day < %s",
                (day_cutoff,),
            )
            removed["chat_send_daily"] = int(cur.rowcount or 0)

        return {k: v for k, v in removed.items() if v > 0}

    def add_broadcast_delivery(
        self, broadcast_id: int, user_id: int, message_id: int
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO broadcast_deliveries (broadcast_id, user_id, message_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (broadcast_id, user_id) DO UPDATE
                SET message_id = EXCLUDED.message_id
                """,
                (broadcast_id, user_id, message_id),
            )

    def get_broadcast_deliveries(
        self, broadcast_id: int
    ) -> list[tuple[int, int]]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT user_id, message_id FROM broadcast_deliveries
                WHERE broadcast_id = %s
                """,
                (broadcast_id,),
            )
            rows = cur.fetchall()
        return [(int(r["user_id"]), int(r["message_id"])) for r in rows]

    def get_broadcast_feedback_vote(
        self, broadcast_id: int, user_id: int
    ) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT vote FROM broadcast_feedback
                WHERE broadcast_id = %s AND user_id = %s
                """,
                (broadcast_id, user_id),
            )
            row = cur.fetchone()
        if not row:
            return None
        vote = int(row["vote"])
        return vote if vote in (1, -1) else None

    def set_broadcast_feedback(
        self, broadcast_id: int, user_id: int, vote: int
    ) -> bool:
        """Store a vote. False when the broadcast row is gone (purged) or vote invalid."""
        if vote not in (1, -1):
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            # INSERT … SELECT avoids FK violations when retention purge already
            # deleted scheduled_broadcasts but Telegram still shows 👍/👎 buttons.
            cur.execute(
                """
                INSERT INTO broadcast_feedback (broadcast_id, user_id, vote)
                SELECT %s, %s, %s
                WHERE EXISTS (
                    SELECT 1 FROM scheduled_broadcasts WHERE id = %s
                )
                ON CONFLICT (broadcast_id, user_id) DO UPDATE
                SET vote = EXCLUDED.vote
                """,
                (broadcast_id, user_id, vote, broadcast_id),
            )
            return cur.rowcount > 0

    def clear_broadcast_feedback(self, broadcast_id: int, user_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM broadcast_feedback WHERE broadcast_id = %s AND user_id = %s",
                (broadcast_id, user_id),
            )

    def get_broadcast_feedback_counts(self, broadcast_id: int) -> tuple[int, int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT vote, COUNT(*) AS c FROM broadcast_feedback
                WHERE broadcast_id = %s
                GROUP BY vote
                """,
                (broadcast_id,),
            )
            rows = cur.fetchall()
        up = down = 0
        for row in rows:
            if int(row["vote"]) == 1:
                up = int(row["c"])
            elif int(row["vote"]) == -1:
                down = int(row["c"])
        return up, down

    def get_bot_stats(self) -> BotStats:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            users = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    WHERE COALESCE(bot_blocked, FALSE) = FALSE
                    UNION
                    SELECT DISTINCT s.owner_id AS id FROM subscriptions s
                    LEFT JOIN users u ON u.user_id = s.owner_id
                    WHERE COALESCE(u.bot_blocked, FALSE) = FALSE
                ) AS u
                """
            )
            notify = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            subs_total = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE s.enabled = TRUE AND COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            subs_enabled = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(DISTINCT s.owner_id) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            unique_owners = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(DISTINCT s.twitch_user_id) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            unique_twitch = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_bot_updates, TRUE) = TRUE
                  AND COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            sys_updates = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_availability_updates, TRUE) = TRUE
                  AND COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            sys_availability = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_other_updates, TRUE) = TRUE
                  AND COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            sys_other = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_promo_updates, TRUE) = TRUE
                  AND COALESCE(u.bot_blocked, FALSE) = FALSE
                """
            )
            sys_promo = int(cur.fetchone()["c"])
            cur.execute(
                "SELECT COUNT(*) AS c FROM users WHERE bot_blocked = TRUE"
            )
            blocked_users = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'en' AND COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            locale_en = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'ru' AND COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            locale_ru = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'uk' AND COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            locale_uk = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'it' AND COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            locale_it = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'es' AND COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            locale_es = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE (locale IS NULL OR locale = '')
                  AND COALESCE(bot_blocked, FALSE) = FALSE
                """
            )
            locale_unset = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE COALESCE(bot_blocked, FALSE) = FALSE
                  AND (
                    COALESCE(premium_stars_until, 0)
                      > EXTRACT(EPOCH FROM NOW())::BIGINT
                    OR COALESCE(premium_twitch_active, FALSE) = TRUE
                    OR (
                      COALESCE(premium_features, '') NOT IN ('', '{}')
                    )
                  )
                """
            )
            premium_paid = int(cur.fetchone()["c"])
            cur.execute("SELECT COUNT(*) AS c FROM max_users")
            max_users = int(cur.fetchone()["c"])
            cur.execute(
                """
                SELECT COUNT(*) AS c FROM max_destinations
                WHERE COALESCE(enabled, FALSE) = TRUE
                """
            )
            max_destinations_enabled = int(cur.fetchone()["c"])
        return BotStats(
            users=users,
            notify_users=notify,
            subscriptions_total=subs_total,
            subscriptions_enabled=subs_enabled,
            subscriptions_disabled=subs_total - subs_enabled,
            unique_owners=unique_owners,
            unique_twitch_channels=unique_twitch,
            premium_paid=premium_paid,
            sys_updates=sys_updates,
            sys_availability=sys_availability,
            sys_other=sys_other,
            sys_promo=sys_promo,
            blocked_users=blocked_users,
            locale_en=locale_en,
            locale_ru=locale_ru,
            locale_uk=locale_uk,
            locale_it=locale_it,
            locale_es=locale_es,
            locale_unset=locale_unset,
            max_users=max_users,
            max_destinations_enabled=max_destinations_enabled,
        )

    def upsert_twitch_sync(
        self,
        owner_id: int,
        twitch_user_id: str,
        refresh_token: str,
        period_days: int,
        next_sync_at: str,
        last_sync_at: str | None = None,
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO twitch_sync (
                    owner_id, twitch_user_id, refresh_token,
                    period_days, next_sync_at, last_sync_at, needs_reauth
                ) VALUES (%s, %s, %s, %s, %s::timestamptz, %s::timestamptz, FALSE)
                ON CONFLICT (owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    refresh_token = EXCLUDED.refresh_token,
                    period_days = EXCLUDED.period_days,
                    next_sync_at = EXCLUDED.next_sync_at,
                    last_sync_at = EXCLUDED.last_sync_at,
                    needs_reauth = FALSE
                """,
                (
                    owner_id,
                    twitch_user_id,
                    enc,
                    period_days,
                    next_sync_at,
                    last_sync_at,
                ),
            )

    def get_twitch_sync(self, owner_id: int) -> TwitchSync | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM twitch_sync WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        sync = _row_to_twitch_sync(row)
        plain = try_decrypt_secret(sync.refresh_token)
        if plain is None:
            self.set_twitch_sync_needs_reauth(owner_id, True)
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE twitch_sync SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            sync.refresh_token = ""
            sync.needs_reauth = True
            return sync
        sync.refresh_token = plain
        return sync

    def delete_twitch_sync(self, owner_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM twitch_sync WHERE owner_id = %s",
                (owner_id,),
            )
            return cur.rowcount > 0

    def set_twitch_sync_period(
        self, owner_id: int, period_days: int, next_sync_at: str
    ) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE twitch_sync
                SET period_days = %s, next_sync_at = %s::timestamptz
                WHERE owner_id = %s
                """,
                (period_days, next_sync_at, owner_id),
            )
            return cur.rowcount > 0

    def update_twitch_sync_tokens(
        self,
        owner_id: int,
        refresh_token: str,
        *,
        last_sync_at: str,
        next_sync_at: str,
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE twitch_sync
                SET refresh_token = %s,
                    last_sync_at = %s::timestamptz,
                    next_sync_at = %s::timestamptz,
                    needs_reauth = FALSE
                WHERE owner_id = %s
                """,
                (enc, last_sync_at, next_sync_at, owner_id),
            )

    def get_due_twitch_syncs(self, now_iso: str) -> list[TwitchSync]:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM twitch_sync
                WHERE next_sync_at <= %s::timestamptz
                  AND COALESCE(needs_reauth, FALSE) = FALSE
                ORDER BY next_sync_at
                """,
                (now_iso,),
            )
            rows = cur.fetchall()
        out: list[TwitchSync] = []
        for r in rows:
            sync = _row_to_twitch_sync(r)
            plain = try_decrypt_secret(sync.refresh_token)
            if plain is None:
                self.set_twitch_sync_needs_reauth(sync.owner_id, True)
                with self._conn() as conn:
                    cur = self._cursor(conn)
                    cur.execute(
                        "UPDATE twitch_sync SET refresh_token = '' WHERE owner_id = %s",
                        (sync.owner_id,),
                    )
                sync.refresh_token = ""
                sync.needs_reauth = True
            else:
                sync.refresh_token = plain
            out.append(sync)
        return out

    def has_any_periodic_twitch_sync(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM twitch_sync
                WHERE period_days > 0
                  AND COALESCE(refresh_token, '') != ''
                  AND COALESCE(needs_reauth, FALSE) = FALSE
                LIMIT 1
                """
            )
            return cur.fetchone() is not None

    def set_twitch_sync_needs_reauth(self, owner_id: int, needs: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE twitch_sync
                SET needs_reauth = %s
                WHERE owner_id = %s
                """,
                (bool(needs), owner_id),
            )

    def upsert_steam_sync(
        self,
        owner_id: int,
        steam_id: str,
        period_days: int,
        next_sync_at: str,
        *,
        last_sync_at: str | None = None,
        sync_giveaways: bool | None = None,
        sync_releases: bool | None = None,
    ) -> None:
        existing = self.get_steam_sync(owner_id)
        giveaways = (
            bool(sync_giveaways)
            if sync_giveaways is not None
            else (existing.sync_giveaways if existing else False)
        )
        releases = (
            bool(sync_releases)
            if sync_releases is not None
            else (existing.sync_releases if existing else False)
        )
        last = last_sync_at if last_sync_at is not None else (
            existing.last_sync_at if existing else None
        )
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO steam_sync (
                    owner_id, steam_id, period_days, next_sync_at, last_sync_at,
                    sync_giveaways, sync_releases
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(owner_id) DO UPDATE SET
                    steam_id = EXCLUDED.steam_id,
                    period_days = EXCLUDED.period_days,
                    next_sync_at = EXCLUDED.next_sync_at,
                    last_sync_at = EXCLUDED.last_sync_at,
                    sync_giveaways = EXCLUDED.sync_giveaways,
                    sync_releases = EXCLUDED.sync_releases
                """,
                (
                    owner_id,
                    str(steam_id),
                    int(period_days),
                    next_sync_at,
                    last,
                    giveaways,
                    releases,
                ),
            )

    def get_steam_sync(self, owner_id: int) -> SteamSync | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM steam_sync WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        return _row_to_steam_sync(row) if row else None

    def delete_steam_sync(self, owner_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM steam_sync WHERE owner_id = %s",
                (owner_id,),
            )
            return cur.rowcount > 0

    def set_steam_sync_period(
        self, owner_id: int, period_days: int, next_sync_at: str
    ) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE steam_sync
                SET period_days = %s, next_sync_at = %s
                WHERE owner_id = %s
                """,
                (period_days, next_sync_at, owner_id),
            )
            return cur.rowcount > 0

    def touch_steam_sync(
        self,
        owner_id: int,
        *,
        last_sync_at: str,
        next_sync_at: str,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE steam_sync
                SET last_sync_at = %s, next_sync_at = %s
                WHERE owner_id = %s
                """,
                (last_sync_at, next_sync_at, owner_id),
            )

    def get_due_steam_syncs(self, now_iso: str) -> list[SteamSync]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM steam_sync
                WHERE next_sync_at <= %s
                  AND period_days > 0
                  AND (sync_giveaways OR sync_releases)
                ORDER BY next_sync_at
                """,
                (now_iso,),
            )
            rows = cur.fetchall()
        return [_row_to_steam_sync(r) for r in rows]

    def has_any_periodic_steam_sync(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM steam_sync
                WHERE period_days > 0
                  AND (sync_giveaways OR sync_releases)
                LIMIT 1
                """
            )
            return cur.fetchone() is not None

    def get_whisper_alert(self, owner_id: int) -> WhisperAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM whisper_alerts WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        alert = _row_to_whisper_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE whisper_alerts SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            alert.refresh_token = ""
        else:
            alert.refresh_token = plain
        return alert

    def get_whisper_alerts_by_twitch_user_id(
        self, twitch_user_id: str
    ) -> list[WhisperAlert]:
        from token_crypto import try_decrypt_secret

        if not twitch_user_id:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM whisper_alerts
                WHERE twitch_user_id = %s AND enabled = TRUE
                ORDER BY owner_id
                """,
                (twitch_user_id,),
            )
            rows = cur.fetchall()
        out: list[WhisperAlert] = []
        for row in rows:
            alert = _row_to_whisper_alert(row)
            plain = try_decrypt_secret(alert.refresh_token)
            if plain is None:
                with self._conn() as conn:
                    cur = self._cursor(conn)
                    cur.execute(
                        "UPDATE whisper_alerts SET refresh_token = '' WHERE owner_id = %s",
                        (alert.owner_id,),
                    )
                alert.refresh_token = ""
            else:
                alert.refresh_token = plain
            out.append(alert)
        return out

    def upsert_whisper_alert(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        eventsub_id: str = "",
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO whisper_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token,
                    eventsub_id = EXCLUDED.eventsub_id
                """,
                (
                    owner_id,
                    bool(enabled),
                    twitch_user_id,
                    twitch_login,
                    enc,
                    eventsub_id,
                ),
            )

    def set_whisper_alert_enabled(
        self,
        owner_id: int,
        enabled: bool,
        *,
        eventsub_id: str | None = None,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if eventsub_id is None:
                cur.execute(
                    "UPDATE whisper_alerts SET enabled = %s WHERE owner_id = %s",
                    (bool(enabled), owner_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE whisper_alerts
                    SET enabled = %s, eventsub_id = %s
                    WHERE owner_id = %s
                    """,
                    (bool(enabled), eventsub_id, owner_id),
                )

    def disable_whisper_alerts_for_twitch_user(self, twitch_user_id: str) -> list[int]:
        if not twitch_user_id:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id FROM whisper_alerts
                WHERE twitch_user_id = %s AND enabled = TRUE
                """,
                (twitch_user_id,),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                UPDATE whisper_alerts
                SET enabled = FALSE, eventsub_id = ''
                WHERE twitch_user_id = %s
                """,
                (twitch_user_id,),
            )
        return [int(r["owner_id"]) for r in rows]

    def get_collab_alert(self, owner_id: int) -> CollabAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM collab_alerts WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        alert = _row_to_collab_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE collab_alerts SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            alert.refresh_token = ""
        else:
            alert.refresh_token = plain
        return alert

    def upsert_collab_alert(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        eventsub_id: str = "",
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO collab_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id, paused_for_reauth
                ) VALUES (%s, %s, %s, %s, %s, %s, FALSE)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token,
                    eventsub_id = EXCLUDED.eventsub_id,
                    paused_for_reauth = FALSE
                """,
                (
                    owner_id,
                    bool(enabled),
                    twitch_user_id,
                    twitch_login,
                    enc,
                    eventsub_id,
                ),
            )

    def disable_collab_alerts_for_twitch_user(self, twitch_user_id: str) -> list[int]:
        if not twitch_user_id:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id FROM collab_alerts
                WHERE twitch_user_id = %s AND enabled = TRUE
                """,
                (twitch_user_id,),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                UPDATE collab_alerts
                SET enabled = FALSE, eventsub_id = ''
                WHERE twitch_user_id = %s
                """,
                (twitch_user_id,),
            )
        return [int(r["owner_id"]) for r in rows]

    def list_collab_subscriptions_for_host(
        self, twitch_user_id: str
    ) -> list[Subscription]:
        if not twitch_user_id:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE twitch_user_id = %s
                  AND enabled = TRUE
                  AND COALESCE(notify_on_collab, FALSE) = TRUE
                  AND TRIM(COALESCE(collab_message_template, '')) <> ''
                  AND COALESCE(delivery_paused, FALSE) = FALSE
                  AND COALESCE(trial_paused, FALSE) = FALSE
                ORDER BY id
                """,
                (twitch_user_id,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def claim_collab_guest_seen(self, session_id: str, guest_user_id: str) -> bool:
        sid = str(session_id or "").strip()
        gid = str(guest_user_id or "").strip()
        if not sid or not gid:
            return True
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO collab_guest_seen (session_id, guest_user_id, seen_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT DO NOTHING
                RETURNING session_id
                """,
                (sid, gid),
            )
            return cur.fetchone() is not None

    def take_collab_paused_for_reauth(self, owner_id: int) -> CollabAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM collab_alerts
                WHERE owner_id = %s AND COALESCE(paused_for_reauth, FALSE) = TRUE
                """,
                (owner_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                """
                UPDATE collab_alerts SET paused_for_reauth = FALSE WHERE owner_id = %s
                """,
                (owner_id,),
            )
        alert = _row_to_collab_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE collab_alerts SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            alert.refresh_token = ""
        else:
            alert.refresh_token = plain
        return alert

    def get_follow_monitor(self, owner_id: int) -> FollowMonitor | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM follow_monitor WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        mon = _row_to_follow_monitor(row)
        plain = try_decrypt_secret(mon.refresh_token)
        if plain is None:
            self.set_follow_monitor_needs_reauth(owner_id, True)
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE follow_monitor SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            mon.refresh_token = ""
            mon.needs_reauth = True
        else:
            mon.refresh_token = plain
        return mon

    def upsert_follow_monitor(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        next_sync_at: str | None = None,
        last_sync_at: str | None = None,
        needs_reauth: bool = False,
        baseline_done: bool | None = None,
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT baseline_done FROM follow_monitor WHERE owner_id = %s",
                (owner_id,),
            )
            existing = cur.fetchone()
            keep_baseline = (
                bool(existing["baseline_done"])
                if existing is not None and baseline_done is None
                else bool(baseline_done) if baseline_done is not None else False
            )
            cur.execute(
                """
                INSERT INTO follow_monitor (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, next_sync_at, last_sync_at,
                    needs_reauth, baseline_done
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s::timestamptz, %s::timestamptz, %s, %s
                )
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token,
                    next_sync_at = COALESCE(
                        EXCLUDED.next_sync_at, follow_monitor.next_sync_at
                    ),
                    last_sync_at = COALESCE(
                        EXCLUDED.last_sync_at, follow_monitor.last_sync_at
                    ),
                    needs_reauth = EXCLUDED.needs_reauth,
                    baseline_done = EXCLUDED.baseline_done
                """,
                (
                    owner_id,
                    bool(enabled),
                    twitch_user_id,
                    twitch_login,
                    enc,
                    next_sync_at,
                    last_sync_at,
                    bool(needs_reauth),
                    keep_baseline,
                ),
            )

    def set_follow_monitor_enabled(self, owner_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if enabled:
                now = datetime.now(timezone.utc).isoformat()
                cur.execute(
                    """
                    UPDATE follow_monitor
                    SET enabled = TRUE,
                        next_sync_at = COALESCE(next_sync_at, %s::timestamptz)
                    WHERE owner_id = %s
                    """,
                    (now, owner_id),
                )
            else:
                # Preserve notify_* — premium-beta-pause: settings stay, runtime pauses.
                cur.execute(
                    """
                    UPDATE follow_monitor
                    SET enabled = FALSE
                    WHERE owner_id = %s
                    """,
                    (owner_id,),
                )

    def set_follow_monitor_notify(
        self,
        owner_id: int,
        *,
        notify_follow: bool | None = None,
        notify_unfollow: bool | None = None,
        notify_live: bool | None = None,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if notify_follow is not None:
                cur.execute(
                    "UPDATE follow_monitor SET notify_follow = %s WHERE owner_id = %s",
                    (bool(notify_follow), owner_id),
                )
            if notify_unfollow is not None:
                cur.execute(
                    "UPDATE follow_monitor SET notify_unfollow = %s WHERE owner_id = %s",
                    (bool(notify_unfollow), owner_id),
                )
            if notify_live is not None:
                cur.execute(
                    "UPDATE follow_monitor SET notify_live = %s WHERE owner_id = %s",
                    (bool(notify_live), owner_id),
                )

    def set_follow_monitor_eventsub_id(self, owner_id: int, eventsub_id: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE follow_monitor SET eventsub_id = %s WHERE owner_id = %s",
                (eventsub_id or "", owner_id),
            )

    def _follow_monitor_from_row(self, row: Any) -> FollowMonitor | None:
        from token_crypto import try_decrypt_secret

        if not row:
            return None
        mon = _row_to_follow_monitor(row)
        plain = try_decrypt_secret(mon.refresh_token)
        if plain is None:
            self.set_follow_monitor_needs_reauth(mon.owner_id, True)
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE follow_monitor SET refresh_token = '' WHERE owner_id = %s",
                    (mon.owner_id,),
                )
            mon.refresh_token = ""
            mon.needs_reauth = True
        else:
            mon.refresh_token = plain
        return mon

    def get_follow_monitor_by_eventsub_id(
        self, eventsub_id: str
    ) -> FollowMonitor | None:
        eid = (eventsub_id or "").strip()
        if not eid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM follow_monitor WHERE eventsub_id = %s",
                (eid,),
            )
            row = cur.fetchone()
        return self._follow_monitor_from_row(row)

    def list_follow_monitors_live_eventsub(self) -> list[FollowMonitor]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM follow_monitor
                WHERE enabled = TRUE
                  AND COALESCE(notify_live, FALSE) = TRUE
                  AND COALESCE(needs_reauth, FALSE) = FALSE
                """
            )
            rows = cur.fetchall()
        out: list[FollowMonitor] = []
        for row in rows:
            mon = self._follow_monitor_from_row(row)
            if mon is not None:
                out.append(mon)
        return out

    def update_follow_monitor_sync(
        self,
        owner_id: int,
        *,
        last_sync_at: str,
        next_sync_at: str,
        refresh_token: str | None = None,
        baseline_done: bool = True,
        needs_reauth: bool = False,
    ) -> None:
        from token_crypto import encrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            if refresh_token is not None:
                enc = encrypt_secret(refresh_token) if refresh_token else ""
                cur.execute(
                    """
                    UPDATE follow_monitor
                    SET last_sync_at = %s::timestamptz,
                        next_sync_at = %s::timestamptz,
                        refresh_token = %s,
                        baseline_done = %s,
                        needs_reauth = %s
                    WHERE owner_id = %s
                    """,
                    (
                        last_sync_at,
                        next_sync_at,
                        enc,
                        bool(baseline_done),
                        bool(needs_reauth),
                        owner_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    UPDATE follow_monitor
                    SET last_sync_at = %s::timestamptz,
                        next_sync_at = %s::timestamptz,
                        baseline_done = %s,
                        needs_reauth = %s
                    WHERE owner_id = %s
                    """,
                    (
                        last_sync_at,
                        next_sync_at,
                        bool(baseline_done),
                        bool(needs_reauth),
                        owner_id,
                    ),
                )

    def set_follow_monitor_needs_reauth(self, owner_id: int, needs: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE follow_monitor SET needs_reauth = %s WHERE owner_id = %s",
                (bool(needs), owner_id),
            )

    def fan_out_twitch_oauth_token(
        self,
        owner_id: int,
        *,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
    ) -> None:
        from token_crypto import encrypt_secret

        self.upsert_user(owner_id)
        enc = encrypt_secret(refresh_token) if refresh_token else ""
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO twitch_sync (
                    owner_id, twitch_user_id, refresh_token,
                    period_days, next_sync_at, last_sync_at, needs_reauth
                ) VALUES (%s, %s, %s, 0, %s::timestamptz, NULL, FALSE)
                ON CONFLICT (owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    refresh_token = EXCLUDED.refresh_token,
                    needs_reauth = FALSE
                """,
                (owner_id, twitch_user_id, enc, now),
            )
            cur.execute(
                """
                INSERT INTO follow_monitor (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, needs_reauth
                ) VALUES (%s, FALSE, %s, %s, %s, FALSE)
                ON CONFLICT (owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token,
                    needs_reauth = FALSE
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            cur.execute(
                """
                INSERT INTO whisper_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id, paused_for_reauth
                ) VALUES (%s, FALSE, %s, %s, %s, '', FALSE)
                ON CONFLICT (owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            cur.execute(
                """
                INSERT INTO collab_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id, paused_for_reauth
                ) VALUES (%s, FALSE, %s, %s, %s, '', FALSE)
                ON CONFLICT (owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            cur.execute(
                """
                INSERT INTO chat_auth (
                    owner_id, twitch_user_id, twitch_login, refresh_token
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT (owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            cur.execute(
                """
                UPDATE users SET
                    premium_twitch_refresh = %s,
                    premium_twitch_needs_reauth = FALSE
                WHERE user_id = %s
                """,
                (enc, owner_id),
            )
            cur.execute(
                """
                UPDATE users
                SET premium_twitch_user_id = %s
                WHERE user_id = %s
                  AND COALESCE(premium_twitch_user_id, '') = ''
                """,
                (twitch_user_id, owner_id),
            )
            cur.execute(
                """
                UPDATE users SET twitch_reauth_notified_at = NULL WHERE user_id = %s
                """,
                (owner_id,),
            )

    def revoke_user_twitch_oauth_tokens(self, owner_id: int) -> None:
        """Clear Twitch OAuth secrets; keep feature settings + follow history.

        Caller should run ``pause_for_twitch_reauth`` so sync-subs / whispers
        can be restored after the next fan-out.
        """
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE twitch_sync
                SET refresh_token = '', needs_reauth = TRUE
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            # Keep enabled / notify_* / baseline / events / followers.
            cur.execute(
                """
                UPDATE follow_monitor
                SET refresh_token = '', needs_reauth = TRUE, eventsub_id = ''
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            cur.execute(
                """
                UPDATE whisper_alerts
                SET refresh_token = '', eventsub_id = ''
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            cur.execute(
                """
                UPDATE collab_alerts
                SET refresh_token = '', eventsub_id = ''
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            cur.execute(
                """
                UPDATE chat_auth
                SET refresh_token = ''
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            cur.execute(
                """
                UPDATE drops_auth
                SET refresh_token = '', access_token = '', access_expires_at = 0
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            cur.execute(
                """
                UPDATE users
                SET premium_twitch_refresh = '',
                    premium_twitch_needs_reauth = FALSE,
                    twitch_reauth_notified_at = NULL
                WHERE user_id = %s
                """,
                (owner_id,),
            )

    def revoke_user_donationalerts_oauth_tokens(self, owner_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM donationalerts_auth WHERE owner_id = %s", (owner_id,)
            )

    def revoke_user_oauth_tokens(self, owner_id: int) -> None:
        self.revoke_user_twitch_oauth_tokens(owner_id)
        self.revoke_user_donationalerts_oauth_tokens(owner_id)

    def list_owners_needing_twitch_reauth(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id AS uid FROM twitch_sync
                WHERE COALESCE(needs_reauth, FALSE) = TRUE
                UNION
                SELECT owner_id AS uid FROM follow_monitor
                WHERE COALESCE(needs_reauth, FALSE) = TRUE
                UNION
                SELECT user_id AS uid FROM users
                WHERE COALESCE(premium_twitch_needs_reauth, FALSE) = TRUE
                """
            )
            rows = cur.fetchall()
        return sorted({int(r["uid"]) for r in rows})

    def mark_twitch_stores_needs_reauth(self, owner_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE twitch_sync SET needs_reauth = TRUE WHERE owner_id = %s",
                (owner_id,),
            )
            cur.execute(
                "UPDATE follow_monitor SET needs_reauth = TRUE WHERE owner_id = %s",
                (owner_id,),
            )
            cur.execute(
                """
                UPDATE users SET premium_twitch_needs_reauth = TRUE
                WHERE user_id = %s
                """,
                (owner_id,),
            )

    def pause_for_twitch_reauth(self, owner_id: int) -> tuple[int, bool]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET enabled = FALSE, paused_for_reauth = TRUE
                WHERE owner_id = %s
                  AND from_twitch_sync = TRUE
                  AND enabled = TRUE
                """,
                (owner_id,),
            )
            subs = int(cur.rowcount)
            cur.execute(
                "SELECT enabled FROM whisper_alerts WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
            whisper_paused = False
            if row and bool(row["enabled"]):
                cur.execute(
                    """
                    UPDATE whisper_alerts
                    SET enabled = FALSE, eventsub_id = '', paused_for_reauth = TRUE
                    WHERE owner_id = %s
                    """,
                    (owner_id,),
                )
                whisper_paused = True
            cur.execute(
                "SELECT enabled FROM collab_alerts WHERE owner_id = %s",
                (owner_id,),
            )
            crow = cur.fetchone()
            if crow and bool(crow["enabled"]):
                cur.execute(
                    """
                    UPDATE collab_alerts
                    SET enabled = FALSE, eventsub_id = '', paused_for_reauth = TRUE
                    WHERE owner_id = %s
                    """,
                    (owner_id,),
                )
        return subs, whisper_paused

    def list_subscriptions_paused_for_reauth(self, owner_id: int) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE owner_id = %s AND COALESCE(paused_for_reauth, FALSE) = TRUE
                ORDER BY id
                """,
                (owner_id,),
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def clear_subscription_paused_for_reauth(
        self, sub_id: int, owner_id: int, *, enabled: bool
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE subscriptions
                SET paused_for_reauth = FALSE, enabled = %s
                WHERE id = %s AND owner_id = %s
                """,
                (bool(enabled), sub_id, owner_id),
            )

    def take_whisper_paused_for_reauth(self, owner_id: int) -> WhisperAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM whisper_alerts
                WHERE owner_id = %s AND COALESCE(paused_for_reauth, FALSE) = TRUE
                """,
                (owner_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                """
                UPDATE whisper_alerts SET paused_for_reauth = FALSE WHERE owner_id = %s
                """,
                (owner_id,),
            )
        alert = _row_to_whisper_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE whisper_alerts SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            alert.refresh_token = ""
        else:
            alert.refresh_token = plain
        return alert

    def get_twitch_reauth_notified_at(self, owner_id: int) -> str | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT twitch_reauth_notified_at FROM users WHERE user_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            val = row["twitch_reauth_notified_at"]
        except (KeyError, IndexError, TypeError):
            return None
        if val is None:
            return None
        return val.isoformat() if hasattr(val, "isoformat") else str(val)

    def set_twitch_reauth_notified_at(
        self, owner_id: int, notified_at: str | None
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if notified_at is None:
                cur.execute(
                    """
                    UPDATE users SET twitch_reauth_notified_at = NULL
                    WHERE user_id = %s
                    """,
                    (owner_id,),
                )
            else:
                cur.execute(
                    """
                    UPDATE users SET twitch_reauth_notified_at = %s::timestamptz
                    WHERE user_id = %s
                    """,
                    (notified_at, owner_id),
                )

    def get_due_follow_monitors(self, now_iso: str) -> list[FollowMonitor]:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM follow_monitor
                WHERE enabled = TRUE
                  AND COALESCE(needs_reauth, FALSE) = FALSE
                  AND next_sync_at IS NOT NULL
                  AND next_sync_at <= %s::timestamptz
                ORDER BY next_sync_at
                """,
                (now_iso,),
            )
            rows = cur.fetchall()
        out: list[FollowMonitor] = []
        for row in rows:
            mon = _row_to_follow_monitor(row)
            plain = try_decrypt_secret(mon.refresh_token)
            if plain is None:
                self.set_follow_monitor_needs_reauth(mon.owner_id, True)
                with self._conn() as conn:
                    cur = self._cursor(conn)
                    cur.execute(
                        "UPDATE follow_monitor SET refresh_token = '' WHERE owner_id = %s",
                        (mon.owner_id,),
                    )
                mon.refresh_token = ""
                mon.needs_reauth = True
            else:
                mon.refresh_token = plain
            out.append(mon)
        return out

    def has_any_enabled_follow_monitor(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM follow_monitor
                WHERE enabled = TRUE AND COALESCE(needs_reauth, FALSE) = FALSE
                LIMIT 1
                """
            )
            return cur.fetchone() is not None

    def get_channel_stats_track(self, owner_id: int) -> ChannelStatsTrack | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM channel_stats_track WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        return _row_to_channel_stats_track(row) if row else None

    def upsert_channel_stats_track(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str,
        twitch_login: str,
        display_name: str = "",
        linked_at: str | None = None,
        last_sample_at: str | None = None,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO channel_stats_track (
                    owner_id, enabled, twitch_user_id, twitch_login, display_name,
                    linked_at, last_sample_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    display_name = EXCLUDED.display_name,
                    linked_at = COALESCE(
                        EXCLUDED.linked_at, channel_stats_track.linked_at
                    ),
                    last_sample_at = COALESCE(
                        EXCLUDED.last_sample_at, channel_stats_track.last_sample_at
                    )
                """,
                (
                    owner_id,
                    enabled,
                    twitch_user_id,
                    twitch_login,
                    display_name,
                    linked_at,
                    last_sample_at,
                ),
            )
            conn.commit()

    def set_channel_stats_track_enabled(self, owner_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE channel_stats_track SET enabled = %s WHERE owner_id = %s",
                (enabled, owner_id),
            )
            conn.commit()

    def list_enabled_channel_stats_tracks(self) -> list[ChannelStatsTrack]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM channel_stats_track
                WHERE enabled IS TRUE AND twitch_user_id != ''
                """
            )
            rows = cur.fetchall()
        return [_row_to_channel_stats_track(r) for r in rows]

    def has_any_enabled_channel_stats(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM channel_stats_track
                WHERE enabled IS TRUE AND twitch_user_id != ''
                LIMIT 1
                """
            )
            return cur.fetchone() is not None

    def add_channel_stats_sample(
        self,
        owner_id: int,
        *,
        sampled_at: str,
        viewer_count: int,
        game_id: str = "",
        game_name: str = "",
        stream_id: str = "",
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO channel_stats_samples (
                    owner_id, sampled_at, viewer_count, game_id, game_name, stream_id
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    owner_id,
                    sampled_at,
                    max(0, int(viewer_count)),
                    game_id or "",
                    game_name or "",
                    stream_id or "",
                ),
            )
            cur.execute(
                """
                UPDATE channel_stats_track
                SET last_sample_at = %s
                WHERE owner_id = %s
                """,
                (sampled_at, owner_id),
            )
            conn.commit()

    def list_channel_stats_samples(
        self, owner_id: int, *, since_iso: str | None = None
    ) -> list[ChannelStatsSample]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if since_iso:
                cur.execute(
                    """
                    SELECT * FROM channel_stats_samples
                    WHERE owner_id = %s AND sampled_at >= %s
                    ORDER BY sampled_at ASC
                    """,
                    (owner_id, since_iso),
                )
            else:
                cur.execute(
                    """
                    SELECT * FROM channel_stats_samples
                    WHERE owner_id = %s
                    ORDER BY sampled_at ASC
                    """,
                    (owner_id,),
                )
            rows = cur.fetchall()
        return [_row_to_channel_stats_sample(r) for r in rows]

    def upsert_max_user(
        self,
        max_user_id: int,
        *,
        username: str = "",
        lang: str = "",
        created_at: str | None = None,
    ) -> MaxUser:
        now = created_at or datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO max_users (max_user_id, username, lang, created_at)
                VALUES (%s, %s, %s, %s::timestamptz)
                ON CONFLICT (max_user_id) DO UPDATE SET
                    username = CASE
                        WHEN EXCLUDED.username != '' THEN EXCLUDED.username
                        ELSE max_users.username
                    END,
                    lang = CASE
                        WHEN EXCLUDED.lang != '' THEN EXCLUDED.lang
                        ELSE max_users.lang
                    END
                RETURNING *
                """,
                (int(max_user_id), username or "", lang or "", now),
            )
            row = cur.fetchone()
        assert row is not None
        return _row_to_max_user(row)

    def get_max_user(self, max_user_id: int) -> MaxUser | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM max_users WHERE max_user_id = %s",
                (int(max_user_id),),
            )
            row = cur.fetchone()
        return _row_to_max_user(row) if row else None

    def get_max_dm_destination(self, max_user_id: int) -> MaxDestination | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM max_destinations
                WHERE max_user_id = %s AND kind = 'dm'
                ORDER BY id ASC
                LIMIT 1
                """,
                (int(max_user_id),),
            )
            row = cur.fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_destination_by_public_id(self, public_id: str) -> MaxDestination | None:
        pid = (public_id or "").strip()
        if not pid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM max_destinations WHERE public_id = %s",
                (pid,),
            )
            row = cur.fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_destination_by_id(self, dest_id: int) -> MaxDestination | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM max_destinations WHERE id = %s",
                (int(dest_id),),
            )
            row = cur.fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_destination_by_chat_id(self, chat_id: int) -> MaxDestination | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM max_destinations
                WHERE chat_id = %s AND kind IN ('chat', 'channel')
                ORDER BY id ASC
                LIMIT 1
                """,
                (int(chat_id),),
            )
            row = cur.fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_official_channel_chat_id(self) -> int | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT chat_id FROM max_official_channel WHERE singleton = 1"
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            cid = int(row["chat_id"] or 0)
        except (TypeError, ValueError):
            return None
        return cid if cid else None

    def set_max_official_channel_chat_id(
        self, chat_id: int, *, link: str = ""
    ) -> None:
        now = datetime.now(timezone.utc)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO max_official_channel (singleton, chat_id, link, updated_at)
                VALUES (1, %s, %s, %s)
                ON CONFLICT (singleton) DO UPDATE SET
                    chat_id = EXCLUDED.chat_id,
                    link = EXCLUDED.link,
                    updated_at = EXCLUDED.updated_at
                """,
                (int(chat_id), (link or "").strip(), now),
            )
            conn.commit()

    def list_max_destinations(
        self, max_user_id: int, *, enabled_only: bool = False
    ) -> list[MaxDestination]:
        sql = "SELECT * FROM max_destinations WHERE max_user_id = %s"
        params: list[object] = [int(max_user_id)]
        if enabled_only:
            sql += " AND enabled = TRUE"
        sql += " ORDER BY kind ASC, id ASC"
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [_row_to_max_destination(r) for r in rows]

    def set_max_destination_enabled(self, dest_id: int, enabled: bool) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE max_destinations SET enabled = %s WHERE id = %s",
                (bool(enabled), int(dest_id)),
            )
            return int(cur.rowcount or 0) > 0

    def consume_max_link_code(self, code: str, *, consumed_at: str | None = None) -> bool:
        raw = (code or "").strip()
        if not raw:
            return False
        now = consumed_at or datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE max_link_codes
                SET consumed_at = %s::timestamptz
                WHERE code = %s AND consumed_at IS NULL
                """,
                (now, raw),
            )
            return int(cur.rowcount or 0) > 0

    def create_max_destination(
        self,
        max_user_id: int,
        *,
        kind: str = "dm",
        chat_id: int | None = None,
        public_id: str,
        webhook_secret: str,
        enabled: bool = True,
        created_at: str | None = None,
    ) -> MaxDestination:
        now = created_at or datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO max_destinations (
                    max_user_id, kind, chat_id, public_id, webhook_secret, enabled, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::timestamptz)
                RETURNING *
                """,
                (
                    int(max_user_id),
                    kind or "dm",
                    chat_id,
                    public_id,
                    webhook_secret,
                    bool(enabled),
                    now,
                ),
            )
            row = cur.fetchone()
        assert row is not None
        return _row_to_max_destination(row)

    def create_max_link_code(
        self,
        *,
        code: str,
        max_user_id: int,
        dest_id: int,
        expires_at: str,
    ) -> MaxLinkCode:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO max_link_codes (code, max_user_id, dest_id, expires_at, consumed_at)
                VALUES (%s, %s, %s, %s::timestamptz, NULL)
                RETURNING *
                """,
                (code, int(max_user_id), int(dest_id), expires_at),
            )
            row = cur.fetchone()
        assert row is not None
        return _row_to_max_link_code(row)

    def get_max_link_code(self, code: str) -> MaxLinkCode | None:
        raw = (code or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM max_link_codes WHERE code = %s",
                (raw,),
            )
            row = cur.fetchone()
        return _row_to_max_link_code(row) if row else None

    def mark_max_delivery_seen(self, delivery_id: str, dest_id: int) -> bool:
        """Return True if newly recorded; False if already seen."""
        did = (delivery_id or "").strip()
        if not did:
            return False
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO max_delivery_log (delivery_id, dest_id, received_at)
                VALUES (%s, %s, %s::timestamptz)
                ON CONFLICT (delivery_id) DO NOTHING
                RETURNING delivery_id
                """,
                (did, int(dest_id), now),
            )
            row = cur.fetchone()
        return row is not None

    def unmark_max_delivery_seen(self, delivery_id: str, dest_id: int) -> None:
        """Release a claimed delivery after its send failed."""
        did = (delivery_id or "").strip()
        if not did:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                DELETE FROM max_delivery_log
                WHERE delivery_id = %s AND dest_id = %s
                """,
                (did, int(dest_id)),
            )

    def has_max_delivery(self, delivery_id: str) -> bool:
        did = (delivery_id or "").strip()
        if not did:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT 1 FROM max_delivery_log WHERE delivery_id = %s",
                (did,),
            )
            row = cur.fetchone()
        return row is not None

    def prune_channel_stats_samples(self, before_iso: str) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM channel_stats_samples WHERE sampled_at < %s",
                (before_iso,),
            )
            n = int(cur.rowcount or 0)
            conn.commit()
        return n

    def add_stream_category_mark(
        self,
        *,
        twitch_user_id: str,
        login: str,
        stream_id: str,
        kind: str,
        marked_at: str,
        game_id: str = "",
        game_name: str = "",
        prev_game_name: str = "",
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO stream_category_marks (
                    twitch_user_id, login, stream_id, kind,
                    game_id, game_name, prev_game_name, marked_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    twitch_user_id or "",
                    login or "",
                    stream_id or "",
                    kind or "",
                    game_id or "",
                    game_name or "",
                    prev_game_name or "",
                    marked_at,
                ),
            )
            conn.commit()

    def list_stream_category_marks(
        self, *, stream_id: str
    ) -> list[StreamCategoryMark]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM stream_category_marks
                WHERE stream_id = %s
                ORDER BY marked_at ASC, id ASC
                """,
                (stream_id,),
            )
            rows = cur.fetchall()
        return [_row_to_stream_category_mark(r) for r in rows]

    def prune_stream_category_marks(self, before_iso: str) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM stream_category_marks WHERE marked_at < %s",
                (before_iso,),
            )
            n = int(cur.rowcount or 0)
            conn.commit()
        return n

    def add_vod_proxy_link(
        self,
        *,
        user_id: int,
        vod_id: str,
        title: str,
        token: str,
        created_at: int,
        expires_at: int,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM vod_proxy_links WHERE user_id = %s AND expires_at <= %s",
                (int(user_id), int(created_at)),
            )
            cur.execute(
                """
                INSERT INTO vod_proxy_links (
                    user_id, vod_id, title, token, created_at, expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    int(user_id),
                    vod_id or "",
                    title or "",
                    token or "",
                    int(created_at),
                    int(expires_at),
                ),
            )
            conn.commit()

    def list_active_vod_proxy_links(
        self, user_id: int, *, now: int
    ) -> list[VodProxyLink]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM vod_proxy_links WHERE user_id = %s AND expires_at <= %s",
                (int(user_id), int(now)),
            )
            conn.commit()
            cur.execute(
                """
                SELECT * FROM vod_proxy_links
                WHERE user_id = %s AND expires_at > %s
                ORDER BY created_at DESC, id DESC
                """,
                (int(user_id), int(now)),
            )
            rows = cur.fetchall()
        return [_row_to_vod_proxy_link(r) for r in rows]

    def list_follow_monitor_followers(
        self, owner_id: int, *, limit: int = 5000, offset: int = 0
    ) -> list[FollowMonitorFollower]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM follow_monitor_followers
                WHERE owner_id = %s
                ORDER BY LOWER(login)
                LIMIT %s OFFSET %s
                """,
                (owner_id, max(1, limit), max(0, offset)),
            )
            rows = cur.fetchall()
        return [_row_to_follow_monitor_follower(r) for r in rows]

    def count_follow_monitor_followers(self, owner_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT COUNT(*) AS c FROM follow_monitor_followers WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        return int(row["c"] if row else 0)

    def follow_monitor_has_follower(self, owner_id: int, twitch_user_id: str) -> bool:
        tid = (twitch_user_id or "").strip()
        if not tid:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM follow_monitor_followers
                WHERE owner_id = %s AND twitch_user_id = %s
                LIMIT 1
                """,
                (owner_id, tid),
            )
            return cur.fetchone() is not None

    def add_follow_monitor_follower(
        self,
        owner_id: int,
        twitch_user_id: str,
        login: str,
        display_name: str,
        followed_at: str,
    ) -> bool:
        tid = (twitch_user_id or "").strip()
        if not tid:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO follow_monitor_followers (
                    owner_id, twitch_user_id, login, display_name, followed_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (owner_id, twitch_user_id) DO NOTHING
                """,
                (owner_id, tid, login or "", display_name or "", followed_at or ""),
            )
            return int(cur.rowcount or 0) > 0

    def replace_follow_monitor_followers(
        self,
        owner_id: int,
        followers: list[tuple[str, str, str, str]],
    ) -> None:
        with self._bulk_conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM follow_monitor_followers WHERE owner_id = %s",
                (owner_id,),
            )
            if followers:
                cur.executemany(
                    """
                    INSERT INTO follow_monitor_followers (
                        owner_id, twitch_user_id, login, display_name, followed_at
                    ) VALUES (%s, %s, %s, %s, %s)
                    """,
                    [
                        (owner_id, tid, login, display, followed)
                        for tid, login, display, followed in followers
                    ],
                )

    def list_follow_monitor_events(
        self,
        owner_id: int,
        *,
        event_type: str | None = None,
        since: str | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[FollowMonitorEvent]:
        clauses = ["owner_id = %s"]
        params: list[Any] = [owner_id]
        if event_type:
            clauses.append("event_type = %s")
            params.append(event_type)
        if since:
            clauses.append("detected_at >= %s::timestamptz")
            params.append(since)
        where = " AND ".join(clauses)
        params.extend([max(1, limit), max(0, offset)])
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT * FROM follow_monitor_events
                WHERE {where}
                ORDER BY detected_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            rows = cur.fetchall()
        return [_row_to_follow_monitor_event(r) for r in rows]

    def count_follow_monitor_events(
        self,
        owner_id: int,
        *,
        event_type: str | None = None,
        since: str | None = None,
    ) -> int:
        clauses = ["owner_id = %s"]
        params: list[Any] = [owner_id]
        if event_type:
            clauses.append("event_type = %s")
            params.append(event_type)
        if since:
            clauses.append("detected_at >= %s::timestamptz")
            params.append(since)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT COUNT(*) AS c FROM follow_monitor_events
                WHERE {where}
                """,
                params,
            )
            row = cur.fetchone()
        return int(row["c"] if row else 0)

    def add_follow_monitor_events(
        self,
        owner_id: int,
        events: list[tuple[str, str, str, str]],
        *,
        detected_at: str,
    ) -> None:
        if not events:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.executemany(
                """
                INSERT INTO follow_monitor_events (
                    owner_id, event_type, twitch_user_id, login,
                    display_name, detected_at
                ) VALUES (%s, %s, %s, %s, %s, %s::timestamptz)
                """,
                [
                    (owner_id, etype, tid, login, display, detected_at)
                    for etype, tid, login, display in events
                ],
            )

    def search_follow_monitor(
        self, owner_id: int, query: str, *, limit: int = 50
    ) -> list[dict[str, str]]:
        q = (query or "").strip().lower()
        if not q:
            return []
        like = f"%{q}%"
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT source, twitch_user_id, login, display_name, at FROM (
                    SELECT 'current'::text AS source, twitch_user_id, login,
                           display_name, followed_at AS at
                    FROM follow_monitor_followers
                    WHERE owner_id = %s
                      AND (LOWER(login) LIKE %s OR LOWER(display_name) LIKE %s)
                    UNION ALL
                    SELECT event_type AS source, twitch_user_id, login,
                           display_name, detected_at::text AS at
                    FROM follow_monitor_events
                    WHERE owner_id = %s
                      AND (LOWER(login) LIKE %s OR LOWER(display_name) LIKE %s)
                ) q
                ORDER BY at DESC
                LIMIT %s
                """,
                (owner_id, like, like, owner_id, like, like, max(1, limit)),
            )
            rows = cur.fetchall()
        return [
            {
                "source": str(r["source"] or ""),
                "twitch_user_id": str(r["twitch_user_id"] or ""),
                "login": str(r["login"] or ""),
                "display_name": str(r["display_name"] or ""),
                "at": str(r["at"] or ""),
            }
            for r in rows
        ]

    def get_chat_auth(self, owner_id: int) -> ChatAuth | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM chat_auth WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        auth = _row_to_chat_auth(row)
        plain = try_decrypt_secret(auth.refresh_token)
        if plain is None:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    "UPDATE chat_auth SET refresh_token = '' WHERE owner_id = %s",
                    (owner_id,),
                )
            auth.refresh_token = ""
        else:
            auth.refresh_token = plain
        return auth

    def get_audio_watch(self, owner_id: int) -> AudioWatch | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM audio_watch WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        watch = _row_to_audio_watch(row)
        if watch.pair_token:
            plain = try_decrypt_secret(watch.pair_token)
            watch.pair_token = plain or ""
        return watch

    def get_audio_watch_by_pair_hash(self, pair_hash: str) -> AudioWatch | None:
        if not pair_hash:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM audio_watch WHERE pair_hash = %s",
                (pair_hash,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return _row_to_audio_watch(row)

    def ensure_audio_watch(self, owner_id: int) -> AudioWatch:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO audio_watch (owner_id) VALUES (%s)
                ON CONFLICT (owner_id) DO NOTHING
                """,
                (owner_id,),
            )
        watch = self.get_audio_watch(owner_id)
        assert watch is not None
        return watch

    def set_audio_watch_enabled(self, owner_id: int, enabled: bool) -> None:
        self.ensure_audio_watch(owner_id)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE audio_watch SET enabled = %s WHERE owner_id = %s",
                (bool(enabled), owner_id),
            )

    def set_audio_watch_dest(self, owner_id: int, dest: str) -> None:
        self.ensure_audio_watch(owner_id)
        value = dest if dest in ("telegram", "chat") else "telegram"
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE audio_watch SET dest = %s WHERE owner_id = %s",
                (value, owner_id),
            )

    def set_audio_watch_pair(
        self, owner_id: int, *, pair_hash: str, pair_token: str
    ) -> None:
        from token_crypto import encrypt_secret

        self.ensure_audio_watch(owner_id)
        enc = encrypt_secret(pair_token) if pair_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE audio_watch
                SET pair_hash = %s, pair_token = %s
                WHERE owner_id = %s
                """,
                (pair_hash, enc, owner_id),
            )

    def touch_audio_watch_agent(
        self, owner_id: int, *, seen_at: int, status: str
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE audio_watch
                SET last_seen_at = %s, agent_status = %s
                WHERE owner_id = %s
                """,
                (int(seen_at), str(status or "")[:64], owner_id),
            )

    def set_audio_watch_problem(self, owner_id: int, problem: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE audio_watch SET last_problem = %s WHERE owner_id = %s",
                (str(problem or "")[:32], owner_id),
            )

    def get_audio_watch_message_ids(self, owner_id: int) -> list[int]:
        import json

        watch = self.get_audio_watch(owner_id)
        if watch is None:
            return []
        try:
            raw = json.loads(watch.alert_message_ids or "[]")
        except json.JSONDecodeError:
            return []
        out: list[int] = []
        if isinstance(raw, list):
            for item in raw:
                try:
                    mid = int(item)
                except (TypeError, ValueError):
                    continue
                if mid > 0:
                    out.append(mid)
        return out

    def set_audio_watch_message_ids(self, owner_id: int, message_ids: list[int]) -> None:
        import json

        clean = [int(mid) for mid in message_ids if int(mid) > 0][-40:]
        self.ensure_audio_watch(owner_id)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE audio_watch SET alert_message_ids = %s WHERE owner_id = %s",
                (json.dumps(clean), owner_id),
            )

    def delete_whisper_alert(self, owner_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("DELETE FROM whisper_alerts WHERE owner_id = %s", (owner_id,))

    def delete_chat_auth(self, owner_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("DELETE FROM chat_auth WHERE owner_id = %s", (owner_id,))

    def upsert_chat_auth(
        self,
        owner_id: int,
        *,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO chat_auth (
                    owner_id, twitch_user_id, twitch_login, refresh_token
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )

    def get_drops_auth(self, owner_id: int) -> DropsAuth | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM drops_auth WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        auth = DropsAuth(
            owner_id=int(row["owner_id"]),
            twitch_user_id=str(row["twitch_user_id"] or ""),
            twitch_login=str(row["twitch_login"] or ""),
            refresh_token=str(row["refresh_token"] or ""),
            digest_enabled=bool(row["digest_enabled"])
            if "digest_enabled" in row.keys()
            else False,
            access_token=str(row["access_token"] or "")
            if "access_token" in row.keys()
            else "",
            access_expires_at=int(row["access_expires_at"] or 0)
            if "access_expires_at" in row.keys()
            else 0,
        )
        plain = try_decrypt_secret(auth.refresh_token)
        access_plain = (
            try_decrypt_secret(auth.access_token) if auth.access_token else ""
        )
        if plain is None or (auth.access_token and access_plain is None):
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    """
                    UPDATE drops_auth
                    SET refresh_token = '', access_token = '', access_expires_at = 0
                    WHERE owner_id = %s
                    """,
                    (owner_id,),
                )
            auth.refresh_token = ""
            auth.access_token = ""
            auth.access_expires_at = 0
        else:
            auth.refresh_token = plain
            auth.access_token = access_plain or ""
        return auth

    def upsert_drops_auth(
        self,
        owner_id: int,
        *,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        access_token: str = "",
        access_expires_at: int = 0,
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        enc_at = encrypt_secret(access_token) if access_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO drops_auth (
                    owner_id, twitch_user_id, twitch_login, refresh_token,
                    access_token, access_expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = EXCLUDED.twitch_user_id,
                    twitch_login = EXCLUDED.twitch_login,
                    refresh_token = EXCLUDED.refresh_token,
                    access_token = EXCLUDED.access_token,
                    access_expires_at = EXCLUDED.access_expires_at
                """,
                (
                    owner_id,
                    twitch_user_id,
                    twitch_login,
                    enc,
                    enc_at,
                    int(access_expires_at or 0),
                ),
            )

    def set_drops_digest_enabled(self, owner_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE drops_auth SET digest_enabled = %s WHERE owner_id = %s",
                (bool(enabled), owner_id),
            )

    def list_drops_digest_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id FROM drops_auth
                WHERE digest_enabled = TRUE
                """
            )
            rows = cur.fetchall()
        return [int(r["owner_id"]) for r in rows]

    def has_any_drops_work(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 WHERE EXISTS (
                    SELECT 1 FROM drops_auth WHERE digest_enabled = TRUE
                ) OR EXISTS (
                    SELECT 1 FROM subscriptions
                    WHERE enabled = TRUE
                      AND COALESCE(notify_on_drops, FALSE) = TRUE
                      AND COALESCE(drops_game_id, '') != ''
                )
                """
            )
            return cur.fetchone() is not None

    def update_drops_auth_refresh(self, owner_id: int, refresh_token: str) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE drops_auth SET refresh_token = %s WHERE owner_id = %s",
                (enc, owner_id),
            )

    def update_drops_auth_access(
        self,
        owner_id: int,
        *,
        access_token: str,
        access_expires_at: int,
        refresh_token: str | None = None,
    ) -> None:
        from token_crypto import encrypt_secret

        enc_at = encrypt_secret(access_token) if access_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            if refresh_token is not None:
                enc_rt = encrypt_secret(refresh_token) if refresh_token else ""
                cur.execute(
                    """
                    UPDATE drops_auth
                    SET access_token = %s, access_expires_at = %s, refresh_token = %s
                    WHERE owner_id = %s
                    """,
                    (enc_at, int(access_expires_at or 0), enc_rt, owner_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE drops_auth
                    SET access_token = %s, access_expires_at = %s
                    WHERE owner_id = %s
                    """,
                    (enc_at, int(access_expires_at or 0), owner_id),
                )

    def delete_drops_auth(self, owner_id: int) -> None:
        # Keep the row so digest_enabled survives re-link / token wipe.
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE drops_auth
                SET refresh_token = '', access_token = '', access_expires_at = 0
                WHERE owner_id = %s
                """,
                (owner_id,),
            )

    @staticmethod
    def _row_to_giveaways_prefs(row: Any) -> GiveawaysPrefs:
        stores: list[str] = []
        platforms: list[str] = []
        try:
            raw_s = json.loads(str(row["stores_json"] or "[]"))
            if isinstance(raw_s, list):
                stores = [str(x) for x in raw_s if str(x)]
        except Exception:
            stores = []
        try:
            raw_p = json.loads(str(row["platforms_json"] or "[]"))
            if isinstance(raw_p, list):
                platforms = [str(x) for x in raw_p if str(x)]
        except Exception:
            platforms = []
        cut_raw = row["deal_cut_min"] if "deal_cut_min" in row else None
        cut: int | None
        if cut_raw is None:
            cut = None
        else:
            try:
                cut_i = int(cut_raw)
            except (TypeError, ValueError):
                cut = None
            else:
                cut = cut_i if 0 <= cut_i <= 99 else None
        return GiveawaysPrefs(
            owner_id=int(row["owner_id"]),
            stores=stores,
            platforms=platforms,
            digest_enabled=bool(row["digest_enabled"]),
            first_digest_sent=bool(row["first_digest_sent"]),
            last_digest_at=int(row["last_digest_at"] or 0),
            deal_cut_min=cut,
        )

    def get_giveaways_prefs(self, owner_id: int) -> GiveawaysPrefs | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM giveaways_prefs WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._row_to_giveaways_prefs(row)

    def upsert_giveaways_prefs(
        self,
        owner_id: int,
        *,
        stores: list[str],
        platforms: list[str],
        digest_enabled: bool | None = None,
        first_digest_sent: bool | None = None,
        last_digest_at: int | None = None,
        deal_cut_min: int | None | object = DEAL_CUT_UNSET,
    ) -> GiveawaysPrefs:
        existing = self.get_giveaways_prefs(owner_id)
        en = (
            bool(digest_enabled)
            if digest_enabled is not None
            else (existing.digest_enabled if existing else False)
        )
        first = (
            bool(first_digest_sent)
            if first_digest_sent is not None
            else (existing.first_digest_sent if existing else False)
        )
        last = (
            int(last_digest_at)
            if last_digest_at is not None
            else (existing.last_digest_at if existing else 0)
        )
        if deal_cut_min is DEAL_CUT_UNSET:
            cut = existing.deal_cut_min if existing else None
        elif deal_cut_min is None:
            cut = None
        else:
            try:
                cut_i = int(deal_cut_min)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                cut = existing.deal_cut_min if existing else None
            else:
                cut = cut_i if 0 <= cut_i <= 99 else None
        stores_json = json.dumps(list(stores), ensure_ascii=False)
        platforms_json = json.dumps(list(platforms), ensure_ascii=False)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO giveaways_prefs (
                    owner_id, stores_json, platforms_json,
                    digest_enabled, first_digest_sent, last_digest_at,
                    deal_cut_min
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner_id) DO UPDATE SET
                    stores_json = EXCLUDED.stores_json,
                    platforms_json = EXCLUDED.platforms_json,
                    digest_enabled = EXCLUDED.digest_enabled,
                    first_digest_sent = EXCLUDED.first_digest_sent,
                    last_digest_at = EXCLUDED.last_digest_at,
                    deal_cut_min = EXCLUDED.deal_cut_min
                """,
                (owner_id, stores_json, platforms_json, en, first, last, cut),
            )
        return GiveawaysPrefs(
            owner_id=owner_id,
            stores=list(stores),
            platforms=list(platforms),
            digest_enabled=en,
            first_digest_sent=first,
            last_digest_at=last,
            deal_cut_min=cut,
        )

    def set_giveaways_digest_enabled(self, owner_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO giveaways_prefs (owner_id, digest_enabled)
                VALUES (%s, %s)
                ON CONFLICT (owner_id) DO UPDATE SET digest_enabled = EXCLUDED.digest_enabled
                """,
                (owner_id, bool(enabled)),
            )

    def list_giveaways_digest_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id FROM giveaways_prefs
                WHERE digest_enabled = TRUE
                  AND stores_json != '[]'
                  AND platforms_json != '[]'
                """
            )
            rows = cur.fetchall()
        return [int(r["owner_id"]) for r in rows]

    def has_any_giveaways_work(self) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM giveaways_prefs
                WHERE stores_json != '[]'
                  AND platforms_json != '[]'
                LIMIT 1
                """
            )
            row = cur.fetchone()
            if row is not None:
                return True
            cur.execute(
                """
                SELECT 1 FROM subscriptions
                WHERE enabled = TRUE
                  AND COALESCE(giveaway_watch_prefs, '') != ''
                LIMIT 1
                """
            )
            row = cur.fetchone()
        return row is not None

    def has_seen_giveaway(
        self, owner_id: int, source: str, external_id: str
    ) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM giveaway_seen
                WHERE owner_id = %s AND source = %s AND external_id = %s
                """,
                (owner_id, source, external_id),
            )
            row = cur.fetchone()
        return row is not None

    def mark_giveaway_seen(
        self,
        owner_id: int,
        source: str,
        external_id: str,
        *,
        seen_at: int,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO giveaway_seen (
                    owner_id, source, external_id, seen_at
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT (owner_id, source, external_id) DO NOTHING
                """,
                (owner_id, source, external_id, int(seen_at)),
            )

    def set_giveaways_last_digest(
        self, owner_id: int, entries: list[GiveawayCatalogEntry]
    ) -> None:
        payload = giveaway_entries_to_json(entries)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO giveaways_prefs (owner_id, last_digest_json)
                VALUES (%s, %s)
                ON CONFLICT (owner_id) DO UPDATE SET
                    last_digest_json = EXCLUDED.last_digest_json
                """,
                (owner_id, payload),
            )

    def get_giveaways_last_digest(
        self, owner_id: int
    ) -> list[GiveawayCatalogEntry]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT last_digest_json FROM giveaways_prefs
                WHERE owner_id = %s
                """,
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return []
        raw = row["last_digest_json"] if "last_digest_json" in row else "[]"
        return giveaway_entries_from_json(str(raw or "[]"))

    @staticmethod
    def _row_to_giveaways_catalog(row: Any) -> GiveawayCatalogEntry:
        plats_raw = json.loads(str(row["platforms_json"] or "[]"))
        plats = tuple(
            str(p) for p in (plats_raw if isinstance(plats_raw, list) else [])
        )
        igdb_raw = row["igdb_id"]
        igdb_id = int(igdb_raw) if igdb_raw is not None else None
        if igdb_id is not None and igdb_id <= 0:
            igdb_id = None
        return GiveawayCatalogEntry(
            source=str(row["source"] or ""),
            external_id=str(row["external_id"] or ""),
            title=str(row["title"] or ""),
            store_id=str(row["store_id"] or ""),
            platform_ids=plats,
            claim_url=str(row["claim_url"] or ""),
            start_at=str(row["start_at"] or ""),
            end_at=str(row["end_at"] or ""),
            description=str(row["description"] or ""),
            image_url=str(row["image_url"] or ""),
            dedupe_key=str(row["dedupe_key"] or ""),
            igdb_id=igdb_id,
            name=str(row["name"] or ""),
            year=str(row["year"] or ""),
            publisher=str(row["publisher"] or ""),
            developer=str(row["developer"] or ""),
            summary=str(row["summary"] or ""),
            cover_url=str(row["cover_url"] or ""),
            refreshed_at=int(row["refreshed_at"] or 0),
        )

    def replace_giveaways_catalog(
        self, entries: list[GiveawayCatalogEntry]
    ) -> None:
        with self._bulk_conn() as conn:
            cur = self._cursor(conn)
            cur.execute("DELETE FROM giveaways_catalog")
            for e in entries:
                cur.execute(
                    """
                    INSERT INTO giveaways_catalog (
                        source, external_id, title, store_id, platforms_json,
                        claim_url, start_at, end_at, description, image_url,
                        dedupe_key, igdb_id, name, year, publisher, developer,
                        summary, cover_url, refreshed_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        e.source,
                        e.external_id,
                        e.title,
                        e.store_id,
                        json.dumps(list(e.platform_ids), ensure_ascii=False),
                        e.claim_url,
                        e.start_at,
                        e.end_at,
                        e.description,
                        e.image_url,
                        e.dedupe_key,
                        e.igdb_id,
                        e.name,
                        e.year,
                        e.publisher,
                        e.developer,
                        e.summary,
                        e.cover_url,
                        int(e.refreshed_at),
                    ),
                )

    def list_giveaways_catalog(self) -> list[GiveawayCatalogEntry]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM giveaways_catalog
                ORDER BY start_at DESC, title ASC
                """
            )
            rows = cur.fetchall()
        return [self._row_to_giveaways_catalog(r) for r in rows]

    def giveaways_catalog_refreshed_at(self) -> int:
        # Negative refreshed_at = snapshot time, IGDB not enriched yet (lazy pages).
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT MAX(ABS(refreshed_at)) AS ts FROM giveaways_catalog"
            )
            row = cur.fetchone()
        if not row or row["ts"] is None:
            return 0
        return int(row["ts"] or 0)

    def get_donationalerts_auth(self, owner_id: int) -> DonationAlertsAuth | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM donationalerts_auth WHERE owner_id = %s",
                (owner_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        auth = DonationAlertsAuth(
            owner_id=int(row["owner_id"]),
            da_user_id=str(row["da_user_id"] or ""),
            da_code=str(row["da_code"] or ""),
            refresh_token=str(row["refresh_token"] or ""),
            access_token=str(row["access_token"] or ""),
            access_expires_at=int(row["access_expires_at"] or 0),
        )
        plain = try_decrypt_secret(auth.refresh_token)
        access_plain = (
            try_decrypt_secret(auth.access_token) if auth.access_token else ""
        )
        if plain is None or (auth.access_token and access_plain is None):
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    """
                    UPDATE donationalerts_auth
                    SET refresh_token = '', access_token = '', access_expires_at = 0
                    WHERE owner_id = %s
                    """,
                    (owner_id,),
                )
            auth.refresh_token = ""
            auth.access_token = ""
            auth.access_expires_at = 0
        else:
            auth.refresh_token = plain
            auth.access_token = access_plain or ""
        return auth

    def upsert_donationalerts_auth(
        self,
        owner_id: int,
        *,
        da_user_id: str,
        da_code: str,
        refresh_token: str,
        access_token: str = "",
        access_expires_at: int = 0,
    ) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        enc_at = encrypt_secret(access_token) if access_token else ""
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO donationalerts_auth (
                    owner_id, da_user_id, da_code, refresh_token,
                    access_token, access_expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT(owner_id) DO UPDATE SET
                    da_user_id = EXCLUDED.da_user_id,
                    da_code = EXCLUDED.da_code,
                    refresh_token = EXCLUDED.refresh_token,
                    access_token = EXCLUDED.access_token,
                    access_expires_at = EXCLUDED.access_expires_at
                """,
                (
                    owner_id,
                    da_user_id,
                    da_code,
                    enc,
                    enc_at,
                    int(access_expires_at or 0),
                ),
            )

    def update_donationalerts_auth_tokens(
        self,
        owner_id: int,
        *,
        refresh_token: str | None = None,
        access_token: str | None = None,
        access_expires_at: int | None = None,
    ) -> None:
        from token_crypto import encrypt_secret

        updates: list[str] = []
        values: list[object] = []
        if refresh_token is not None:
            updates.append("refresh_token = %s")
            values.append(encrypt_secret(refresh_token) if refresh_token else "")
        if access_token is not None:
            updates.append("access_token = %s")
            values.append(encrypt_secret(access_token) if access_token else "")
        if access_expires_at is not None:
            updates.append("access_expires_at = %s")
            values.append(int(access_expires_at or 0))
        if not updates:
            return
        values.append(owner_id)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"UPDATE donationalerts_auth SET {', '.join(updates)} "
                "WHERE owner_id = %s",
                values,
            )

    def delete_donationalerts_auth(self, owner_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM donationalerts_auth WHERE owner_id = %s",
                (owner_id,),
            )

    def has_seen_drop_campaign(
        self, owner_id: int, campaign_id: str, subscription_id: int
    ) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM drop_campaign_seen
                WHERE owner_id = %s AND campaign_id = %s AND subscription_id = %s
                """,
                (owner_id, campaign_id, subscription_id),
            )
            return cur.fetchone() is not None

    def mark_drop_campaign_seen(
        self,
        owner_id: int,
        campaign_id: str,
        subscription_id: int,
        *,
        first_seen_at: str,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO drop_campaign_seen (
                    owner_id, campaign_id, subscription_id, first_seen_at
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (owner_id, campaign_id, subscription_id, first_seen_at),
            )

    def has_seen_drop_claim(self, owner_id: int, drop_id: str) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM drop_claim_seen
                WHERE owner_id = %s AND drop_id = %s
                """,
                (owner_id, drop_id),
            )
            return cur.fetchone() is not None

    def mark_drop_claim_seen(
        self, owner_id: int, drop_id: str, *, first_seen_at: str
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO drop_claim_seen (
                    owner_id, drop_id, first_seen_at
                ) VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (owner_id, drop_id, first_seen_at),
            )

    def has_seen_drop_stream(
        self, owner_id: int, subscription_id: int, stream_id: str
    ) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM drop_stream_seen
                WHERE owner_id = %s AND subscription_id = %s AND stream_id = %s
                """,
                (owner_id, subscription_id, stream_id),
            )
            return cur.fetchone() is not None

    def mark_drop_stream_seen(
        self,
        owner_id: int,
        subscription_id: int,
        stream_id: str,
        *,
        first_seen_at: str,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO drop_stream_seen (
                    owner_id, subscription_id, stream_id, first_seen_at
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (owner_id, subscription_id, stream_id, first_seen_at),
            )

    _DROP_STREAM_ALERT_ID = "__alert__"

    def get_drop_stream_alert_at(
        self, owner_id: int, subscription_id: int
    ) -> str | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT first_seen_at FROM drop_stream_seen
                WHERE owner_id = %s AND subscription_id = %s AND stream_id = %s
                """,
                (owner_id, subscription_id, self._DROP_STREAM_ALERT_ID),
            )
            row = cur.fetchone()
        return str(row["first_seen_at"]) if row else None

    def mark_drop_stream_alert(
        self, owner_id: int, subscription_id: int, *, at: str
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO drop_stream_seen (
                    owner_id, subscription_id, stream_id, first_seen_at
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT (owner_id, subscription_id, stream_id)
                DO UPDATE SET first_seen_at = EXCLUDED.first_seen_at
                """,
                (owner_id, subscription_id, self._DROP_STREAM_ALERT_ID, at),
            )

    def get_chat_send_count(self, owner_id: int, day: str) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT count FROM chat_send_daily WHERE owner_id = %s AND day = %s",
                (owner_id, day),
            )
            row = cur.fetchone()
        return int(row["count"]) if row else 0

    def increment_chat_send_count(self, owner_id: int, day: str) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO chat_send_daily (owner_id, day, count)
                VALUES (%s, %s, 1)
                ON CONFLICT(owner_id, day) DO UPDATE SET
                    count = chat_send_daily.count + 1
                """,
                (owner_id, day),
            )
            cur.execute(
                "SELECT count FROM chat_send_daily WHERE owner_id = %s AND day = %s",
                (owner_id, day),
            )
            row = cur.fetchone()
        return int(row["count"]) if row else 1

    def delete_synced_subscriptions_missing(
        self, owner_id: int, keep_twitch_user_ids: set[str], *, to_cart: bool = True
    ) -> list[str]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE owner_id = %s AND from_twitch_sync = TRUE
                  AND COALESCE(sync_user_edited, FALSE) = FALSE
                """,
                (owner_id,),
            )
            rows = cur.fetchall()
            removed_logins: dict[str, str] = {}
            for r in rows:
                if str(r["twitch_user_id"]) in keep_twitch_user_ids:
                    continue
                sub = _row_to_sub(r)
                login = str(sub.twitch_username or sub.twitch_user_id or "").strip()
                if login:
                    removed_logins.setdefault(login.lower(), login)
                if to_cart:
                    payload = _subscription_cart_snapshot(sub)
                    deleted_at = datetime.now(timezone.utc)
                    cur.execute(
                        """
                        INSERT INTO deleted_subscriptions_cart (
                            owner_id, is_demo, deleted_at, subscription_json
                        ) VALUES (%s, %s, %s, %s)
                        """,
                        (
                            owner_id,
                            bool(sub.is_demo),
                            deleted_at,
                            json.dumps(payload, ensure_ascii=False),
                        ),
                    )
                cur.execute(
                    "DELETE FROM subscriptions WHERE id = %s AND owner_id = %s",
                    (int(sub.id), owner_id),
                )
            return [removed_logins[k] for k in sorted(removed_logins)]

    def get_unfollowed_manual_alert_streamers(
        self,
        owner_id: int,
        keep_twitch_user_ids: set[str],
        *,
        is_demo: bool = False,
    ) -> list[dict[str, str]]:
        """Real Twitch streamers not in follows that still have manual stream alerts.

        Excludes synthetic rows (game/category watch, Drops, release, giveaway)
        and non-Twitch platforms (ext:* / stream_platform != twitch) — those are
        not Twitch follows and must not trigger sync-unfollow prompts.
        """
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_user_id, twitch_username FROM subscriptions
                WHERE owner_id = %s AND is_demo = %s
                  AND COALESCE(category_watch_prefs, '') = ''
                  AND COALESCE(release_watch_prefs, '') = ''
                  AND COALESCE(giveaway_watch_prefs, '') = ''
                  AND twitch_user_id NOT LIKE 'cw:%%'
                  AND twitch_user_id NOT LIKE 'drops:%%'
                  AND twitch_user_id NOT LIKE 'rel:%%'
                  AND twitch_user_id NOT LIKE 'gvw:%%'
                  AND twitch_user_id NOT LIKE 'ext:%%'
                  AND COALESCE(stream_platform, 'twitch') = 'twitch'
                """,
                (owner_id, bool(is_demo)),
            )
            rows = cur.fetchall()
        by_uid: dict[str, str] = {}
        for r in rows:
            uid = str(r["twitch_user_id"] or "").strip()
            if not uid or uid in keep_twitch_user_ids:
                continue
            login = str(r["twitch_username"] or "").strip().lower() or uid
            by_uid.setdefault(uid, login)
        return [
            {"user_id": uid, "user_login": login}
            for uid, login in sorted(by_uid.items(), key=lambda x: x[1])
        ]

    def delete_subscriptions_for_twitch_users(
        self,
        owner_id: int,
        twitch_user_ids: set[str],
        *,
        is_demo: bool = False,
        to_cart: bool = True,
    ) -> int:
        ids = {str(u).strip() for u in twitch_user_ids if str(u).strip()}
        if not ids:
            return 0
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE owner_id = %s AND is_demo = %s
                """,
                (owner_id, bool(is_demo)),
            )
            rows = cur.fetchall()
            removed = 0
            for r in rows:
                if str(r["twitch_user_id"]) not in ids:
                    continue
                sub = _row_to_sub(r)
                if to_cart:
                    payload = _subscription_cart_snapshot(sub)
                    deleted_at = datetime.now(timezone.utc)
                    cur.execute(
                        """
                        INSERT INTO deleted_subscriptions_cart (
                            owner_id, is_demo, deleted_at, subscription_json
                        ) VALUES (%s, %s, %s, %s)
                        """,
                        (
                            owner_id,
                            bool(sub.is_demo),
                            deleted_at,
                            json.dumps(payload, ensure_ascii=False),
                        ),
                    )
                cur.execute(
                    "DELETE FROM subscriptions WHERE id = %s AND owner_id = %s",
                    (int(sub.id), owner_id),
                )
                removed += 1
            return removed

    def beta_enrollment_explicit(self, user_id: int, feature_id: str) -> bool | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT enrolled FROM user_beta_enrollments
                WHERE user_id = %s AND feature_id = %s
                """,
                (user_id, feature_id),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return bool(row["enrolled"])

    def set_beta_enrollment(
        self, user_id: int, feature_id: str, enrolled: bool
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if enrolled:
                cur.execute(
                    """
                    INSERT INTO user_beta_enrollments
                        (user_id, feature_id, enrolled, opted_in_at, opted_out_at)
                    VALUES (%s, %s, TRUE, NOW(), NULL)
                    ON CONFLICT (user_id, feature_id) DO UPDATE SET
                        enrolled = TRUE,
                        opted_in_at = EXCLUDED.opted_in_at,
                        opted_out_at = NULL
                    """,
                    (user_id, feature_id),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO user_beta_enrollments
                        (user_id, feature_id, enrolled, opted_in_at, opted_out_at)
                    VALUES (%s, %s, FALSE, NOW(), NOW())
                    ON CONFLICT (user_id, feature_id) DO UPDATE SET
                        enrolled = FALSE,
                        opted_out_at = EXCLUDED.opted_out_at
                    """,
                    (user_id, feature_id),
                )

    def clear_beta_enrollment(self, user_id: int, feature_id: str) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM user_beta_enrollments WHERE user_id = %s AND feature_id = %s",
                (user_id, feature_id),
            )

    def list_beta_enrolled_user_ids(self, feature_ids: list[str]) -> list[int]:
        unique = list(dict.fromkeys(str(fid) for fid in feature_ids if str(fid)))
        if not unique:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT e.user_id AS user_id
                FROM user_beta_enrollments e
                LEFT JOIN users u ON u.user_id = e.user_id
                WHERE e.enrolled = TRUE
                  AND e.feature_id = ANY(%s)
                  AND COALESCE(u.bot_blocked, FALSE) = FALSE
                """,
                (unique,),
            )
            rows = cur.fetchall()
        return sorted(int(r["user_id"]) for r in rows)

    def user_has_beta_enrollment(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM user_beta_enrollments
                WHERE user_id = %s AND enrolled = TRUE
                LIMIT 1
                """,
                (user_id,),
            )
            row = cur.fetchone()
        return row is not None

    def ensure_beta_announce_baseline(self, feature_ids: list[str]) -> None:
        unique = list(dict.fromkeys(str(fid) for fid in feature_ids if str(fid)))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT 1 FROM schema_flags WHERE name = %s",
                ("beta_announce_baseline_v1",),
            )
            if cur.fetchone():
                return
            for fid in unique:
                cur.execute(
                    """
                    INSERT INTO beta_feature_announcements (feature_id, announced_at)
                    VALUES (%s, NOW())
                    ON CONFLICT (feature_id) DO NOTHING
                    """,
                    (fid,),
                )
            cur.execute(
                "INSERT INTO schema_flags(name) VALUES ('beta_announce_baseline_v1')"
            )

    def list_announced_beta_feature_ids(self) -> list[str]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("SELECT feature_id FROM beta_feature_announcements")
            rows = cur.fetchall()
        return [str(r["feature_id"]) for r in rows]

    def mark_beta_feature_announced(self, feature_id: str) -> None:
        fid = str(feature_id or "").strip()
        if not fid:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO beta_feature_announcements (feature_id, announced_at)
                VALUES (%s, NOW())
                ON CONFLICT (feature_id) DO NOTHING
                """,
                (fid,),
            )

    @staticmethod
    def _premium_channel_from_row(row) -> PremiumChannel:
        paid = row["paid_at"]
        paid_s = paid.isoformat() if hasattr(paid, "isoformat") else str(paid or "")
        return PremiumChannel(
            twitch_user_id=str(row["twitch_user_id"]),
            twitch_login=str(row["twitch_login"]).lower(),
            display_name=str(row["display_name"] or row["twitch_login"]),
            owner_telegram_id=int(row["owner_telegram_id"]),
            charge_id=str(row["charge_id"] or ""),
            paid_at=paid_s,
            until_unix=int(row["until_unix"] or 0),
            canceled=bool(row["canceled"]),
        )

    def is_premium_channel_login(self, login: str) -> bool:
        key = (login or "").strip().lower()
        if not key:
            return False
        now = int(time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM premium_channels
                WHERE twitch_login = %s AND until_unix > %s
                """,
                (key, now),
            )
            row = cur.fetchone()
        return row is not None

    def list_premium_channel_logins(self) -> list[str]:
        now = int(time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_login FROM premium_channels
                WHERE until_unix > %s
                ORDER BY twitch_login
                """,
                (now,),
            )
            rows = cur.fetchall()
        return [str(r["twitch_login"]).lower() for r in rows]

    def list_premium_channels(self) -> list[PremiumChannel]:
        now = int(time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels
                WHERE until_unix > %s
                ORDER BY paid_at DESC
                """,
                (now,),
            )
            rows = cur.fetchall()
        return [self._premium_channel_from_row(r) for r in rows]

    def list_premium_channels_for_owner(self, owner_telegram_id: int) -> list[PremiumChannel]:
        now = int(time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels
                WHERE owner_telegram_id = %s AND until_unix > %s
                ORDER BY paid_at DESC
                """,
                (int(owner_telegram_id), now),
            )
            rows = cur.fetchall()
        return [self._premium_channel_from_row(r) for r in rows]

    def get_premium_channel(self, twitch_user_id: str) -> PremiumChannel | None:
        uid = str(twitch_user_id or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels WHERE twitch_user_id = %s
                """,
                (uid,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._premium_channel_from_row(row)

    def upsert_premium_channel(
        self,
        *,
        twitch_user_id: str,
        twitch_login: str,
        display_name: str,
        owner_telegram_id: int,
        charge_id: str,
        until_unix: int = 0,
        canceled: bool = False,
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO premium_channels (
                    twitch_user_id, twitch_login, display_name,
                    owner_telegram_id, charge_id, paid_at,
                    until_unix, canceled, pay_reminded_until
                ) VALUES (%s, %s, %s, %s, %s, NOW(), %s, %s, 0)
                ON CONFLICT (twitch_user_id) DO UPDATE SET
                    twitch_login = EXCLUDED.twitch_login,
                    display_name = EXCLUDED.display_name,
                    owner_telegram_id = EXCLUDED.owner_telegram_id,
                    charge_id = EXCLUDED.charge_id,
                    paid_at = NOW(),
                    until_unix = EXCLUDED.until_unix,
                    canceled = EXCLUDED.canceled,
                    pay_reminded_until = 0
                """,
                (
                    str(twitch_user_id),
                    str(twitch_login).strip().lower(),
                    str(display_name or twitch_login),
                    int(owner_telegram_id),
                    str(charge_id or ""),
                    int(until_unix or 0),
                    bool(canceled),
                ),
            )

    def set_premium_channel_canceled(self, twitch_user_id: str, canceled: bool) -> None:
        uid = str(twitch_user_id or "").strip()
        if not uid:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE premium_channels SET canceled = %s WHERE twitch_user_id = %s",
                (bool(canceled), uid),
            )

    def get_premium_channel_by_charge(self, charge_id: str) -> PremiumChannel | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels
                WHERE charge_id = %s
                """,
                (cid,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._premium_channel_from_row(row)

    def delete_premium_channel_by_charge(self, charge_id: str) -> bool:
        cid = str(charge_id or "").strip()
        if not cid:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM premium_channels WHERE charge_id = %s",
                (cid,),
            )
            return int(cur.rowcount or 0) > 0

    def upsert_streamer_telegram_link(
        self,
        *,
        twitch_login: str,
        url: str,
        source: str,
        chat_id: int | None = None,
    ) -> None:
        login = str(twitch_login or "").strip().lower()
        link = str(url or "").strip()
        src = str(source or "").strip().lower()
        if not login or not link or not src:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO streamer_telegram_links (
                    twitch_login, url, source, chat_id, updated_at
                ) VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (twitch_login, url, source) DO UPDATE SET
                    chat_id = COALESCE(EXCLUDED.chat_id, streamer_telegram_links.chat_id),
                    updated_at = NOW()
                """,
                (login, link, src, chat_id),
            )

    def list_streamer_telegram_urls(
        self, twitch_login: str, *, source: str | None = None
    ) -> list[str]:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return []
        src = str(source or "").strip().lower() or None
        with self._conn() as conn:
            cur = self._cursor(conn)
            if src:
                cur.execute(
                    """
                    SELECT DISTINCT url
                    FROM streamer_telegram_links
                    WHERE twitch_login = %s AND source = %s
                    ORDER BY url
                    """,
                    (login, src),
                )
            else:
                cur.execute(
                    """
                    SELECT DISTINCT url
                    FROM streamer_telegram_links
                    WHERE twitch_login = %s
                    ORDER BY url
                    """,
                    (login,),
                )
            rows = cur.fetchall()
        return [str(r["url"]) for r in rows if r["url"]]

    def replace_curated_streamer_telegram_links(
        self, twitch_login: str, urls: list[str]
    ) -> None:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return
        wanted = sorted({str(u).strip() for u in urls if str(u or "").strip()})
        with self._conn() as conn:
            cur = self._cursor(conn)
            for link in wanted:
                cur.execute(
                    """
                    INSERT INTO streamer_telegram_links (
                        twitch_login, url, source, chat_id, updated_at
                    ) VALUES (%s, %s, 'curated', NULL, NOW())
                    ON CONFLICT (twitch_login, url, source) DO UPDATE SET
                        updated_at = NOW()
                    """,
                    (login, link),
                )
            if wanted:
                cur.execute(
                    """
                    DELETE FROM streamer_telegram_links
                    WHERE twitch_login = %s AND source = 'curated'
                      AND NOT (url = ANY(%s))
                    """,
                    (login, wanted),
                )
            else:
                cur.execute(
                    """
                    DELETE FROM streamer_telegram_links
                    WHERE twitch_login = %s AND source = 'curated'
                    """,
                    (login,),
                )
            cur.execute(
                """
                DELETE FROM streamer_telegram_links
                WHERE twitch_login = %s AND source = 'helix'
                """,
                (login,),
            )

    def get_hide_streamer_telegram_all(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT hide_streamer_telegram_all FROM users WHERE user_id = %s",
                (int(user_id),),
            )
            row = cur.fetchone()
        return bool(row["hide_streamer_telegram_all"]) if row else False

    def set_hide_streamer_telegram_all(self, user_id: int, hidden: bool) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE users SET
                    hide_streamer_telegram_all = %s
                WHERE user_id = %s
                """,
                (bool(hidden), int(user_id)),
            )

    def is_streamer_telegram_hidden_for(
        self, user_id: int, twitch_login: str
    ) -> bool:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM streamer_telegram_hidden
                WHERE user_id = %s AND twitch_login = %s
                """,
                (int(user_id), login),
            )
            row = cur.fetchone()
        return row is not None

    def set_streamer_telegram_hidden_for(
        self, user_id: int, twitch_login: str, hidden: bool
    ) -> None:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return
        uid = int(user_id)
        with self._conn() as conn:
            cur = self._cursor(conn)
            if hidden:
                cur.execute(
                    """
                    INSERT INTO streamer_telegram_hidden (user_id, twitch_login)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id, twitch_login) DO NOTHING
                    """,
                    (uid, login),
                )
            else:
                cur.execute(
                    """
                    DELETE FROM streamer_telegram_hidden
                    WHERE user_id = %s AND twitch_login = %s
                    """,
                    (uid, login),
                )

    def has_streamer_telegram_hides(self, user_id: int) -> bool:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM streamer_telegram_hidden
                WHERE user_id = %s LIMIT 1
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
        return row is not None

    def clear_streamer_telegram_hides(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM streamer_telegram_hidden WHERE user_id = %s",
                (int(user_id),),
            )
            return int(cur.rowcount or 0)

    def find_user_id_by_premium_charge(self, charge_id: str) -> int | None:
        from premium import parse_premium_features_blob

        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT user_id FROM users WHERE premium_stars_charge_id = %s",
                (cid,),
            )
            row = cur.fetchone()
            if row:
                return int(row["user_id"])
            cur.execute(
                """
                SELECT owner_telegram_id AS user_id
                FROM premium_channels WHERE charge_id = %s
                """,
                (cid,),
            )
            row = cur.fetchone()
            if row:
                return int(row["user_id"])
            cur.execute(
                "SELECT invitee_id AS user_id FROM referral_credits WHERE charge_id = %s",
                (cid,),
            )
            row = cur.fetchone()
            if row:
                return int(row["user_id"])
            cur.execute(
                """
                SELECT buyer_id AS user_id
                FROM premium_gifts WHERE charge_id = %s
                """,
                (cid,),
            )
            row = cur.fetchone()
            if row:
                return int(row["user_id"])
            cur.execute(
                """
                SELECT user_id, premium_features FROM users
                WHERE position(%s in premium_features) > 0
                """,
                (cid,),
            )
            for r in cur.fetchall():
                _features, charges, _canceled = parse_premium_features_blob(
                    r["premium_features"] or ""
                )
                if cid in charges.values():
                    return int(r["user_id"])
            cur.execute(
                "SELECT user_id FROM premium_purchases WHERE charge_id = %s",
                (cid,),
            )
            row = cur.fetchone()
            if row:
                return int(row["user_id"])
        return None

    @staticmethod
    def _row_to_premium_gift(row) -> PremiumGift:
        return PremiumGift(
            token=str(row["token"] or ""),
            buyer_id=int(row["buyer_id"] or 0),
            kind=str(row["kind"] or ""),
            charge_id=str(row["charge_id"] or ""),
            stars=int(row["stars"] or 0),
            message=str(row["message"] or ""),
            image_file_id=str(row["image_file_id"] or ""),
            status=str(row["status"] or "pending"),
            recipient_id=int(row["recipient_id"] or 0),
            until_unix=int(row["until_unix"] or 0),
            created_at=str(row["created_at"] or ""),
            redeemed_at=str(row["redeemed_at"] or ""),
        )

    def create_premium_gift(
        self,
        *,
        buyer_id: int,
        kind: str,
        charge_id: str,
        stars: int,
    ) -> PremiumGift:
        cid = str(charge_id or "").strip()
        kind_s = str(kind or "").strip()
        if not cid or kind_s not in ("month", "year", "life"):
            raise ValueError("invalid gift params")
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = %s",
                (cid,),
            )
            existing = cur.fetchone()
            if existing:
                return self._row_to_premium_gift(existing)
            for _ in range(8):
                token = secrets.token_urlsafe(12)
                try:
                    cur.execute(
                        """
                        INSERT INTO premium_gifts (
                            token, buyer_id, kind, charge_id, stars
                        ) VALUES (%s, %s, %s, %s, %s)
                        """,
                        (token, int(buyer_id), kind_s, cid, int(stars)),
                    )
                    cur.execute(
                        "SELECT * FROM premium_gifts WHERE token = %s",
                        (token,),
                    )
                    row = cur.fetchone()
                    return self._row_to_premium_gift(row)
                except Exception:
                    conn.rollback()
                    cur = self._cursor(conn)
                    continue
            raise RuntimeError("failed to allocate premium gift token")

    def get_premium_gift(self, token: str) -> PremiumGift | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM premium_gifts WHERE token = %s",
                (raw,),
            )
            row = cur.fetchone()
        return self._row_to_premium_gift(row) if row else None

    def find_premium_gift_by_charge(self, charge_id: str) -> PremiumGift | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = %s",
                (cid,),
            )
            row = cur.fetchone()
        return self._row_to_premium_gift(row) if row else None

    def update_premium_gift_customize(
        self,
        token: str,
        *,
        message: str | None = None,
        image_file_id: str | None = None,
    ) -> PremiumGift | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM premium_gifts WHERE token = %s",
                (raw,),
            )
            row = cur.fetchone()
            if not row or str(row["status"] or "") not in ("pending", "ready"):
                return None
            msg = str(row["message"] or "") if message is None else str(message)
            img = (
                str(row["image_file_id"] or "")
                if image_file_id is None
                else str(image_file_id)
            )
            cur.execute(
                """
                UPDATE premium_gifts
                SET message = %s, image_file_id = %s
                WHERE token = %s
                """,
                (msg, img, raw),
            )
            cur.execute(
                "SELECT * FROM premium_gifts WHERE token = %s",
                (raw,),
            )
            row = cur.fetchone()
        return self._row_to_premium_gift(row) if row else None

    def mark_premium_gift_ready(self, token: str) -> PremiumGift | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE premium_gifts SET status = 'ready'
                WHERE token = %s AND status = 'pending'
                """,
                (raw,),
            )
            if (cur.rowcount or 0) <= 0:
                cur.execute(
                    "SELECT * FROM premium_gifts WHERE token = %s",
                    (raw,),
                )
                row = cur.fetchone()
                if row and str(row["status"] or "") == "ready":
                    return self._row_to_premium_gift(row)
                return None
            cur.execute(
                "SELECT * FROM premium_gifts WHERE token = %s",
                (raw,),
            )
            row = cur.fetchone()
        return self._row_to_premium_gift(row) if row else None

    def redeem_premium_gift(
        self, token: str, recipient_id: int, *, until_unix: int
    ) -> PremiumGift | None:
        raw = (token or "").strip()
        rid = int(recipient_id or 0)
        if not raw or rid <= 0:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE premium_gifts
                SET status = 'redeemed',
                    recipient_id = %s,
                    until_unix = %s,
                    redeemed_at = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
                WHERE token = %s AND status = 'ready'
                """,
                (rid, int(until_unix), raw),
            )
            if (cur.rowcount or 0) <= 0:
                return None
            cur.execute(
                "SELECT * FROM premium_gifts WHERE token = %s",
                (raw,),
            )
            row = cur.fetchone()
        return self._row_to_premium_gift(row) if row else None

    def revoke_premium_gift_by_charge(self, charge_id: str) -> PremiumGift | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = %s",
                (cid,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                """
                UPDATE premium_gifts SET status = 'revoked'
                WHERE charge_id = %s AND status <> 'revoked'
                """,
                (cid,),
            )
            cur.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = %s",
                (cid,),
            )
            row = cur.fetchone()
        return self._row_to_premium_gift(row) if row else None

    @staticmethod
    def _normalize_promo_code(code: str) -> str:
        return str(code or "").strip().lower()

    @staticmethod
    def _row_to_premium_promo(row) -> PremiumPromoCode:
        return PremiumPromoCode(
            code=str(row["code"] or ""),
            discount_percent=int(row["discount_percent"] or 0),
            valid_from=int(row["valid_from"] or 0),
            valid_until=int(row["valid_until"] or 0),
            excluded_kinds=str(row["excluded_kinds"] or ""),
        )

    def get_premium_promo_code(self, code: str) -> PremiumPromoCode | None:
        key = self._normalize_promo_code(code)
        if not key:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT code, discount_percent, valid_from, valid_until, excluded_kinds
                FROM premium_promo_codes WHERE code = %s
                """,
                (key,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._row_to_premium_promo(row)

    def list_active_premium_promo_codes(
        self, *, now: int | None = None
    ) -> list[PremiumPromoCode]:
        ts = int(now if now is not None else time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT code, discount_percent, valid_from, valid_until, excluded_kinds
                FROM premium_promo_codes
                WHERE valid_from <= %s AND valid_until >= %s
                ORDER BY code
                """,
                (ts, ts),
            )
            rows = cur.fetchall()
        return [self._row_to_premium_promo(r) for r in rows]

    def has_premium_promo_redemption(self, code: str, user_id: int) -> bool:
        key = self._normalize_promo_code(code)
        if not key:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 FROM premium_promo_redemptions
                WHERE code = %s AND user_id = %s
                """,
                (key, user_id),
            )
            row = cur.fetchone()
        return row is not None

    def redeem_premium_promo(
        self, code: str, user_id: int, *, charge_id: str = ""
    ) -> bool:
        key = self._normalize_promo_code(code)
        if not key:
            return False
        now = int(time.time())
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO premium_promo_redemptions
                    (code, user_id, redeemed_at, charge_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (code, user_id) DO NOTHING
                """,
                (key, user_id, now, str(charge_id or "")),
            )
            return cur.rowcount > 0

    def get_referral_credit_by_charge(
        self, charge_id: str
    ) -> ReferralCreditRef | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT referrer_id, invitee_id, charge_id, stars_paid, commission_stars
                FROM referral_credits WHERE charge_id = %s
                """,
                (cid,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return ReferralCreditRef(
            referrer_id=int(row["referrer_id"]),
            invitee_id=int(row["invitee_id"]),
            charge_id=str(row["charge_id"] or ""),
            stars_paid=int(row["stars_paid"] or 0),
            commission_stars=int(row["commission_stars"] or 0),
        )

    def delete_referral_credit_by_charge(self, charge_id: str) -> bool:
        cid = str(charge_id or "").strip()
        if not cid:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM referral_credits WHERE charge_id = %s",
                (cid,),
            )
            return int(cur.rowcount or 0) > 0

    def ensure_alert_share_token(
        self,
        owner_id: int,
        source_sub_id: int,
        snapshot: dict[str, Any],
        *,
        purpose: str = "share",
    ) -> str:
        purpose = (purpose or "share").strip() or "share"
        payload = json.dumps(snapshot, ensure_ascii=False)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT token FROM alert_share_tokens
                WHERE source_sub_id = %s AND purpose = %s
                """,
                (int(source_sub_id), purpose),
            )
            row = cur.fetchone()
            if row:
                token = str(row["token"])
                cur.execute(
                    """
                    UPDATE alert_share_tokens
                    SET owner_id = %s, snapshot_json = %s
                    WHERE token = %s
                    """,
                    (int(owner_id), payload, token),
                )
                return token
            for _ in range(8):
                token = secrets.token_urlsafe(12)
                try:
                    cur.execute(
                        """
                        INSERT INTO alert_share_tokens (
                            token, owner_id, source_sub_id, snapshot_json, purpose
                        ) VALUES (%s, %s, %s, %s, %s)
                        """,
                        (token, int(owner_id), int(source_sub_id), payload, purpose),
                    )
                    return token
                except Exception:
                    conn.rollback()
                    cur = self._cursor(conn)
                    continue
            raise RuntimeError("failed to allocate alert share token")

    def get_alert_share_snapshot(self, token: str) -> dict[str, Any] | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT snapshot_json FROM alert_share_tokens
                WHERE token = %s
                """,
                (raw,),
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["snapshot_json"] or "{}")
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def upsert_pending_alert_job(
        self,
        job_name: str,
        *,
        kind: str,
        sub_id: int,
        due_at: str,
        payload: dict | None = None,
    ) -> None:
        name = (job_name or "").strip()
        if not name:
            return
        blob = json.dumps(payload or {}, ensure_ascii=False, default=str)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO pending_alert_jobs (
                    job_name, kind, sub_id, due_at, payload_json
                ) VALUES (%s, %s, %s, %s::timestamptz, %s)
                ON CONFLICT (job_name) DO UPDATE SET
                    kind = EXCLUDED.kind,
                    sub_id = EXCLUDED.sub_id,
                    due_at = EXCLUDED.due_at,
                    payload_json = EXCLUDED.payload_json
                """,
                (name, kind, int(sub_id), due_at, blob),
            )

    def delete_pending_alert_job(self, job_name: str) -> bool:
        name = (job_name or "").strip()
        if not name:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM pending_alert_jobs WHERE job_name = %s",
                (name,),
            )
            return cur.rowcount > 0

    def has_pending_alert_job(self, job_name: str) -> bool:
        name = (job_name or "").strip()
        if not name:
            return False
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT 1 FROM pending_alert_jobs WHERE job_name = %s LIMIT 1",
                (name,),
            )
            return cur.fetchone() is not None

    def list_pending_alert_jobs(self) -> list:
        from db.models import PendingAlertJob

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT job_name, kind, sub_id, due_at, payload_json
                FROM pending_alert_jobs
                ORDER BY due_at
                """
            )
            rows = cur.fetchall()
        out: list[PendingAlertJob] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            due = row["due_at"]
            out.append(
                PendingAlertJob(
                    job_name=str(row["job_name"]),
                    kind=str(row["kind"] or ""),
                    sub_id=int(row["sub_id"] or 0),
                    due_at=due.isoformat() if hasattr(due, "isoformat") else str(due),
                    payload=payload,
                )
            )
        return out

    def create_ai_clips_job(
        self, owner_id: int, *, vod_id: str, vod_title: str
    ) -> int | None:
        try:
            with self._conn() as conn:
                cur = self._cursor(conn)
                cur.execute(
                    """
                    INSERT INTO ai_clips_jobs (owner_id, vod_id, vod_title, status)
                    VALUES (%s, %s, %s, 'queued')
                    RETURNING id
                    """,
                    (int(owner_id), str(vod_id), str(vod_title or "")[:200]),
                )
                row = cur.fetchone()
                return int(row["id"])
        except self._psycopg.errors.UniqueViolation:
            return None

    def update_ai_clips_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        peaks_json: str | None = None,
        clips_json: str | None = None,
        error: str | None = None,
        progress_pct: int | None = None,
    ) -> None:
        sets: list[str] = ["updated_at = NOW()"]
        args: list[object] = []
        if status is not None:
            sets.append("status = %s")
            args.append(status)
        if peaks_json is not None:
            sets.append("peaks_json = %s")
            args.append(peaks_json)
        if clips_json is not None:
            sets.append("clips_json = %s")
            args.append(clips_json)
        if error is not None:
            sets.append("error = %s")
            args.append(error)
        if progress_pct is not None:
            sets.append("progress_pct = %s")
            args.append(max(0, min(100, int(progress_pct))))
        if len(sets) == 1:
            return
        args.append(int(job_id))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"UPDATE ai_clips_jobs SET {', '.join(sets)} WHERE id = %s",
                args,
            )

    def _ai_clips_job_from_row(self, row):
        from db.models import AiClipsJob

        return AiClipsJob(
            id=int(row["id"]),
            owner_id=int(row["owner_id"]),
            vod_id=str(row["vod_id"] or ""),
            vod_title=str(row["vod_title"] or ""),
            status=str(row["status"] or ""),
            peaks_json=str(row["peaks_json"] or ""),
            clips_json=str(row["clips_json"] or ""),
            error=str(row["error"] or ""),
            progress_pct=int(row["progress_pct"] or 0),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_ai_clips_job(self, job_id: int):
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs WHERE id = %s
                """,
                (int(job_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def get_done_ai_clips_job(self, owner_id: int, *, vod_id: str):
        vid = str(vod_id or "").strip()
        if not vid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = %s AND vod_id = %s AND status = 'done'
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id), vid),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def get_active_ai_clips_job(self, owner_id: int):
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = %s
                  AND status IN ('queued', 'analyzing', 'creating')
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def get_active_ai_clips_job_for_vod(self, owner_id: int, *, vod_id: str):
        vid = str(vod_id or "").strip()
        if not vid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = %s AND vod_id = %s
                  AND status IN ('queued', 'analyzing', 'creating')
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id), vid),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def list_active_ai_clips_jobs(self, owner_id: int) -> list:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = %s
                  AND status IN ('queued', 'analyzing', 'creating')
                ORDER BY id
                """,
                (int(owner_id),),
            )
            rows = cur.fetchall()
        return [self._ai_clips_job_from_row(r) for r in rows]

    def list_resumable_ai_clips_jobs(self) -> list:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE status IN ('queued', 'analyzing', 'creating')
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [self._ai_clips_job_from_row(r) for r in rows]

    def count_active_ai_clips_jobs(self, *, owner_id: int | None = None) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if owner_id is None:
                cur.execute(
                    """
                    SELECT COUNT(*) AS n FROM ai_clips_jobs
                    WHERE status IN ('queued', 'analyzing', 'creating')
                    """
                )
            else:
                cur.execute(
                    """
                    SELECT COUNT(*) AS n FROM ai_clips_jobs
                    WHERE status IN ('queued', 'analyzing', 'creating')
                      AND owner_id = %s
                    """,
                    (int(owner_id),),
                )
            row = cur.fetchone()
        return int(row["n"] if row else 0)

    def _ai_clips_auto_from_row(self, row):
        from db.models import AiClipsAuto

        return AiClipsAuto(
            owner_id=int(row["owner_id"]),
            enabled=bool(row["enabled"]),
            twitch_user_id=str(row["twitch_user_id"] or ""),
            last_vod_id=str(row["last_vod_id"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_ai_clips_auto(self, owner_id: int):
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id, enabled, twitch_user_id, last_vod_id, updated_at
                FROM ai_clips_auto WHERE owner_id = %s
                """,
                (int(owner_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._ai_clips_auto_from_row(row)

    def set_ai_clips_auto_enabled(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str = "",
        last_vod_id: str = "",
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO ai_clips_auto (
                    owner_id, enabled, twitch_user_id, last_vod_id, updated_at
                ) VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (owner_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    twitch_user_id = CASE
                        WHEN EXCLUDED.twitch_user_id != '' THEN EXCLUDED.twitch_user_id
                        ELSE ai_clips_auto.twitch_user_id
                    END,
                    last_vod_id = CASE
                        WHEN EXCLUDED.last_vod_id != '' THEN EXCLUDED.last_vod_id
                        ELSE ai_clips_auto.last_vod_id
                    END,
                    updated_at = NOW()
                """,
                (
                    int(owner_id),
                    bool(enabled),
                    str(twitch_user_id or ""),
                    str(last_vod_id or ""),
                ),
            )

    def update_ai_clips_auto_last_vod(
        self, owner_id: int, *, last_vod_id: str
    ) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                UPDATE ai_clips_auto
                SET last_vod_id = %s, updated_at = NOW()
                WHERE owner_id = %s
                """,
                (str(last_vod_id or ""), int(owner_id)),
            )

    def list_enabled_ai_clips_auto(self) -> list:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT owner_id, enabled, twitch_user_id, last_vod_id, updated_at
                FROM ai_clips_auto
                WHERE enabled = TRUE
                ORDER BY owner_id
                """
            )
            rows = cur.fetchall()
        return [self._ai_clips_auto_from_row(r) for r in rows]

    def create_clip_compilation_job(
        self, owner_id: int, *, period: str, token: str
    ) -> int:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO clip_compilation_jobs
                    (owner_id, period, status, token)
                VALUES (%s, %s, 'queued', %s)
                RETURNING id
                """,
                (int(owner_id), str(period or ""), str(token or "")),
            )
            row = cur.fetchone()
            return int(row["id"])

    def update_clip_compilation_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        path: str | None = None,
        error: str | None = None,
        progress_pct: int | None = None,
        expires_at: str | None = None,
    ) -> None:
        sets: list[str] = ["updated_at = NOW()"]
        args: list[object] = []
        if status is not None:
            sets.append("status = %s")
            args.append(status)
        if path is not None:
            sets.append("path = %s")
            args.append(path)
        if error is not None:
            sets.append("error = %s")
            args.append(error)
        if progress_pct is not None:
            sets.append("progress_pct = %s")
            args.append(max(0, min(100, int(progress_pct))))
        if expires_at is not None:
            sets.append("expires_at = %s")
            args.append(expires_at)
        if len(sets) == 1:
            return
        args.append(int(job_id))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"UPDATE clip_compilation_jobs SET {', '.join(sets)} WHERE id = %s",
                args,
            )

    def _clip_compilation_job_from_row(self, row):
        from db.models import ClipCompilationJob

        exp = row["expires_at"]
        if exp is None:
            exp_s = ""
        elif hasattr(exp, "isoformat"):
            exp_s = exp.isoformat()
        else:
            exp_s = str(exp or "")
        return ClipCompilationJob(
            id=int(row["id"]),
            owner_id=int(row["owner_id"]),
            period=str(row["period"] or ""),
            status=str(row["status"] or ""),
            token=str(row["token"] or ""),
            path=str(row["path"] or ""),
            error=str(row["error"] or ""),
            progress_pct=int(row["progress_pct"] or 0),
            expires_at=exp_s,
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_clip_compilation_job(self, job_id: int):
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs WHERE id = %s
                """,
                (int(job_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._clip_compilation_job_from_row(row)

    def get_active_clip_compilation_job(self, owner_id: int):
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE owner_id = %s
                  AND status IN ('queued', 'fetching', 'building')
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._clip_compilation_job_from_row(row)

    def get_clip_compilation_by_token(self, token: str):
        tok = str(token or "").strip()
        if not tok:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE token = %s AND status = 'done'
                ORDER BY id DESC
                LIMIT 1
                """,
                (tok,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return self._clip_compilation_job_from_row(row)

    def list_resumable_clip_compilation_jobs(self) -> list:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE status IN ('queued', 'fetching', 'building')
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [self._clip_compilation_job_from_row(r) for r in rows]

    def list_expired_clip_compilation_jobs(self, *, now_iso: str | None = None) -> list:
        with self._conn() as conn:
            cur = self._cursor(conn)
            if now_iso:
                cur.execute(
                    """
                    SELECT id, owner_id, period, status, token, path, error,
                           progress_pct, expires_at, created_at, updated_at
                    FROM clip_compilation_jobs
                    WHERE status = 'done'
                      AND expires_at IS NOT NULL
                      AND expires_at <= %s::timestamptz
                    ORDER BY id
                    """,
                    (now_iso,),
                )
            else:
                cur.execute(
                    """
                    SELECT id, owner_id, period, status, token, path, error,
                           progress_pct, expires_at, created_at, updated_at
                    FROM clip_compilation_jobs
                    WHERE status = 'done'
                      AND expires_at IS NOT NULL
                      AND expires_at <= NOW()
                    ORDER BY id
                    """
                )
            rows = cur.fetchall()
        return [self._clip_compilation_job_from_row(r) for r in rows]

    def delete_clip_compilation_job(self, job_id: int) -> None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "DELETE FROM clip_compilation_jobs WHERE id = %s",
                (int(job_id),),
            )

    _IGDB_TABLES = frozenset({
        "igdb_games",
        "igdb_companies",
        "igdb_genres",
        "igdb_game_modes",
        "igdb_external_twitch",
        "igdb_external_steam",
        "igdb_involved",
        "igdb_covers",
        "igdb_artworks",
        "igdb_release_dates",
        "igdb_platforms",
    })
    _IGDB_PK: dict[str, tuple[str, ...]] = {
        "igdb_games": ("id",),
        "igdb_companies": ("id",),
        "igdb_genres": ("id",),
        "igdb_game_modes": ("id",),
        "igdb_external_twitch": ("twitch_uid",),
        "igdb_external_steam": ("steam_uid",),
        "igdb_involved": ("game_id", "company_id"),
        "igdb_covers": ("id",),
        "igdb_artworks": ("id",),
        "igdb_release_dates": ("id",),
        "igdb_platforms": ("id",),
    }

    def has_any_igdb_ignore_users(self) -> bool:
        from twitch import IGNORE_IGDB_BETA_ID

        if self.list_beta_enrolled_user_ids([IGNORE_IGDB_BETA_ID]):
            return True
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 AS ok FROM users
                WHERE COALESCE(global_ignore_igdb, '[]') NOT IN ('', '[]')
                LIMIT 1
                """
            )
            return bool(cur.fetchone())

    def has_any_game_cover_subs(self) -> bool:
        from twitch import GAME_COVER_IMAGE_ID

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT 1 AS ok FROM subscriptions
                WHERE image_file_id = %s
                LIMIT 1
                """,
                (GAME_COVER_IMAGE_ID,),
            )
            return bool(cur.fetchone())

    def igdb_table_count(self, table: str) -> int:
        if table not in self._IGDB_TABLES:
            raise ValueError(table)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            row = cur.fetchone()
        return int(row["n"] or 0)

    def igdb_replace_rows(
        self,
        table: str,
        columns: tuple[str, ...],
        row_batches,
    ) -> int:
        """Merge dump batches: upsert by PK, delete rows missing from the dump."""
        if table not in self._IGDB_TABLES:
            raise ValueError(table)
        pk = self._IGDB_PK[table]
        if any(c not in columns for c in pk):
            raise ValueError(f"pk {pk} not in columns for {table}")
        placeholders = ", ".join("%s" for _ in columns)
        cols = ", ".join(columns)
        pk_list = ", ".join(pk)
        non_pk = [c for c in columns if c not in pk]
        if non_pk:
            set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in non_pk)
            distinct = " OR ".join(
                f"{table}.{c} IS DISTINCT FROM EXCLUDED.{c}" for c in non_pk
            )
            upsert_sql = (
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT ({pk_list}) DO UPDATE SET {set_clause} "
                f"WHERE {distinct}"
            )
        else:
            upsert_sql = (
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT ({pk_list}) DO NOTHING"
            )
        if len(pk) == 1:
            pk0 = pk[0]
            # twitch_uid / steam_uid are TEXT PKs; numeric ids are BIGINT.
            pk_type = "TEXT" if pk0 in ("twitch_uid", "steam_uid") else "BIGINT"
            temp_ddl = (
                f"CREATE TEMP TABLE _igdb_dump_ids "
                f"({pk0} {pk_type} PRIMARY KEY) ON COMMIT DROP"
            )
            temp_ins = (
                f"INSERT INTO _igdb_dump_ids ({pk0}) VALUES (%s) "
                f"ON CONFLICT DO NOTHING"
            )
            delete_sql = (
                f"DELETE FROM {table} t WHERE NOT EXISTS "
                f"(SELECT 1 FROM _igdb_dump_ids d WHERE d.{pk0} = t.{pk0})"
            )
            pk_idx = columns.index(pk0)

            def pk_tuples(batch: list[tuple]) -> list[tuple]:
                return [(row[pk_idx],) for row in batch]

        else:
            temp_ddl = (
                "CREATE TEMP TABLE _igdb_dump_ids ("
                "game_id BIGINT NOT NULL, company_id BIGINT NOT NULL, "
                "PRIMARY KEY (game_id, company_id)"
                ") ON COMMIT DROP"
            )
            temp_ins = (
                "INSERT INTO _igdb_dump_ids (game_id, company_id) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING"
            )
            delete_sql = (
                f"DELETE FROM {table} t WHERE NOT EXISTS ("
                "SELECT 1 FROM _igdb_dump_ids d "
                "WHERE d.game_id = t.game_id AND d.company_id = t.company_id)"
            )
            gi, ci = columns.index("game_id"), columns.index("company_id")

            def pk_tuples(batch: list[tuple]) -> list[tuple]:
                return [(row[gi], row[ci]) for row in batch]

        seen = 0
        with self._bulk_conn() as conn:
            cur = self._cursor(conn)
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            before = int((cur.fetchone() or {}).get("n") or 0)
            cur.execute(temp_ddl)
            for batch in row_batches:
                if not batch:
                    continue
                if table == "igdb_involved":
                    batch = [(g, c, bool(d), bool(p)) for g, c, d, p in batch]
                cur.executemany(upsert_sql, batch)
                cur.executemany(temp_ins, pk_tuples(batch))
                seen += len(batch)
            cur.execute(delete_sql)
            deleted = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            cur.execute(f"SELECT COUNT(*) AS n FROM {table}")
            after = int((cur.fetchone() or {}).get("n") or 0)
        logger.info(
            "IGDB merge table=%s seen=%s before=%s after=%s deleted~=%s",
            table,
            seen,
            before,
            after,
            deleted,
        )
        return after

    def igdb_set_dump_state(
        self, endpoint: str, dump_updated_at: int, row_count: int
    ) -> None:
        import time as _time

        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO igdb_dump_state
                    (endpoint, dump_updated_at, synced_at, row_count)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (endpoint) DO UPDATE SET
                    dump_updated_at = EXCLUDED.dump_updated_at,
                    synced_at = EXCLUDED.synced_at,
                    row_count = EXCLUDED.row_count
                """,
                (
                    str(endpoint),
                    int(dump_updated_at or 0),
                    int(_time.time()),
                    int(row_count or 0),
                ),
            )

    def igdb_get_dump_state(self, endpoint: str) -> dict[str, int] | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT dump_updated_at, synced_at, row_count
                FROM igdb_dump_state WHERE endpoint = %s
                """,
                (str(endpoint),),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "dump_updated_at": int(row["dump_updated_at"] or 0),
            "synced_at": int(row["synced_at"] or 0),
            "row_count": int(row["row_count"] or 0),
        }

    def get_stream_poll_snapshot(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute("SELECT payload FROM stream_poll_snapshot WHERE id = 1")
            row = cur.fetchone()
        if not row:
            return None
        raw = row["payload"]
        if not raw:
            return None
        if isinstance(raw, dict):
            return raw
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def set_stream_poll_snapshot(self, payload: dict[str, Any]) -> None:
        blob = json.dumps(payload if isinstance(payload, dict) else {})
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO stream_poll_snapshot (id, payload, updated_at)
                VALUES (1, %s, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    payload = EXCLUDED.payload,
                    updated_at = NOW()
                """,
                (blob,),
            )

    def get_schedule_day_snapshot(
        self, twitch_user_id: str
    ) -> dict[str, list[dict[str, str]]] | None:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT days_json FROM schedule_day_snapshot WHERE twitch_user_id = %s",
                (str(twitch_user_id),),
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["days_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        out: dict[str, list[dict[str, str]]] = {}
        for day, segs in data.items():
            if not isinstance(segs, list):
                continue
            cleaned: list[dict[str, str]] = []
            for seg in segs:
                if isinstance(seg, dict) and seg.get("id"):
                    cleaned.append(
                        {
                            "id": str(seg.get("id") or ""),
                            "start": str(seg.get("start") or ""),
                            "title": str(seg.get("title") or ""),
                            "game": str(seg.get("game") or ""),
                        }
                    )
            out[str(day)] = cleaned
        return out

    def set_schedule_day_snapshot(
        self, twitch_user_id: str, days: dict[str, list[dict[str, str]]]
    ) -> None:
        blob = json.dumps(days if isinstance(days, dict) else {})
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO schedule_day_snapshot (twitch_user_id, days_json, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (twitch_user_id) DO UPDATE SET
                    days_json = EXCLUDED.days_json,
                    updated_at = NOW()
                """,
                (str(twitch_user_id), blob),
            )

    def mark_schedule_cancel_notified(self, sub_id: int, day: str) -> None:
        from datetime import date, timedelta

        from schedule_cancel import prune_notified_days

        sub = self.get_subscription_by_id(sub_id)
        if not sub:
            return
        try:
            current = json.loads(sub.schedule_cancel_notified_days or "[]")
        except (TypeError, json.JSONDecodeError):
            current = []
        if not isinstance(current, list):
            current = []
        days = [str(x) for x in current if str(x or "").strip()]
        key = str(day or "").strip()
        if key and key not in days:
            days.append(key)
        keep_after = date.today() - timedelta(days=14)
        days = prune_notified_days(days, keep_after=keep_after)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "UPDATE subscriptions SET schedule_cancel_notified_days = %s WHERE id = %s",
                (json.dumps(days), sub_id),
            )

    def igdb_search_by_name(
        self, table: str, query: str, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        from search_normalize import search_tokens

        allowed = {
            "igdb_companies",
            "igdb_genres",
            "igdb_game_modes",
        }
        if table not in allowed:
            raise ValueError(table)
        tokens = search_tokens(query)
        if not tokens:
            return []
        lim = max(1, min(20, int(limit)))
        where = " AND ".join(["name ILIKE %s"] * len(tokens))
        params: list[Any] = [f"%{t}%" for t in tokens]
        params.append(lim)
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT id, name FROM {table}
                WHERE {where}
                ORDER BY LENGTH(name) ASC, name ASC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
        return [{"id": int(r["id"]), "name": str(r["name"])} for r in rows]

    def igdb_game_meta_for_twitch(self, twitch_uid: str) -> dict[str, Any] | None:
        uid = str(twitch_uid or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = %s",
                (uid,),
            )
            ext = cur.fetchone()
            if not ext:
                return None
            game_id = int(ext["game_id"])
            cur.execute(
                "SELECT genres, game_modes FROM igdb_games WHERE id = %s",
                (game_id,),
            )
            game = cur.fetchone()
            if not game:
                return None
            cur.execute(
                """
                SELECT company_id, is_developer, is_publisher
                FROM igdb_involved WHERE game_id = %s
                """,
                (game_id,),
            )
            inv = cur.fetchall()

        def _ids(raw: str) -> list[int]:
            return [int(x) for x in str(raw or "").split(",") if x.isdigit()]

        developers: list[int] = []
        publishers: list[int] = []
        for row in inv:
            cid = int(row["company_id"])
            if row["is_developer"]:
                developers.append(cid)
            if row["is_publisher"]:
                publishers.append(cid)
        return {
            "genres": _ids(game["genres"]),
            "game_modes": _ids(game["game_modes"]),
            "developers": developers,
            "publishers": publishers,
        }

    def _igdb_twitch_game_rows(
        self, sql: str, params: tuple, n: int
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(sql, params)
            rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            name = str(r["name"] or "").strip()
            uid = str(r["twitch_uid"] or "").strip()
            if not name or not uid:
                continue
            out.append(
                {
                    "id": int(r["id"]),
                    "name": name,
                    "twitch_uid": uid,
                    "external_games": [
                        {
                            "uid": uid,
                            "external_game_source": 14,
                            "category": 14,
                        }
                    ],
                }
            )
            if len(out) >= n:
                break
        return out

    def igdb_random_twitch_games(self, n: int = 5) -> list[dict[str, Any]]:
        want = max(1, min(20, int(n)))
        return self._igdb_twitch_game_rows(
            """
            SELECT g.id, g.name, e.twitch_uid
            FROM igdb_games g
            JOIN igdb_external_twitch e ON e.game_id = g.id
            WHERE g.version_parent IS NULL AND BTRIM(g.name) != ''
            ORDER BY RANDOM()
            LIMIT %s
            """,
            (want,),
            want,
        )

    def igdb_recent_twitch_games(
        self, n: int = 5, *, window: int = 50
    ) -> list[dict[str, Any]]:
        import random as _random

        want = max(1, min(20, int(n)))
        pool_n = max(want, min(100, int(window)))
        rows = self._igdb_twitch_game_rows(
            """
            SELECT g.id, g.name, e.twitch_uid
            FROM igdb_games g
            JOIN igdb_external_twitch e ON e.game_id = g.id
            WHERE g.version_parent IS NULL
              AND BTRIM(g.name) != ''
              AND g.first_release_date IS NOT NULL
            ORDER BY g.first_release_date DESC
            LIMIT %s
            """,
            (pool_n,),
            pool_n,
        )
        if len(rows) <= want:
            return rows
        return _random.sample(rows, want)

    def igdb_top_twitch_games(self, n: int = 5) -> list[dict[str, Any]]:
        import random as _random

        want = max(1, min(20, int(n)))
        rows = self._igdb_twitch_game_rows(
            """
            SELECT g.id, g.name, e.twitch_uid
            FROM igdb_games g
            JOIN igdb_external_twitch e ON e.game_id = g.id
            WHERE g.version_parent IS NULL AND BTRIM(g.name) != ''
            ORDER BY g.total_rating_count DESC
            LIMIT 100
            """,
            (),
            100,
        )
        if len(rows) <= want:
            return rows
        return _random.sample(rows, want)

    def igdb_cover_image_id_for_twitch(self, twitch_uid: str) -> str | None:
        uid = str(twitch_uid or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = %s",
                (uid,),
            )
            ext = cur.fetchone()
            if not ext:
                return None
            game_id = int(ext["game_id"])
            cur.execute(
                "SELECT cover_id FROM igdb_games WHERE id = %s",
                (game_id,),
            )
            game = cur.fetchone()
            cover_id = (
                int(game["cover_id"])
                if game and game["cover_id"] is not None
                else None
            )
            if cover_id:
                cur.execute(
                    "SELECT image_id FROM igdb_covers WHERE id = %s",
                    (cover_id,),
                )
                row = cur.fetchone()
                if row and row["image_id"]:
                    return str(row["image_id"]).strip() or None
            cur.execute(
                """
                SELECT image_id FROM igdb_covers
                WHERE game_id = %s AND BTRIM(image_id) != ''
                LIMIT 1
                """,
                (game_id,),
            )
            row = cur.fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
            cur.execute(
                """
                SELECT image_id FROM igdb_artworks
                WHERE game_id = %s AND BTRIM(image_id) != ''
                LIMIT 1
                """,
                (game_id,),
            )
            row = cur.fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
        return None

    def igdb_summary_for_twitch(self, twitch_uid: str) -> str | None:
        uid = str(twitch_uid or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = %s",
                (uid,),
            )
            ext = cur.fetchone()
            if not ext:
                return None
            cur.execute(
                "SELECT summary FROM igdb_games WHERE id = %s",
                (int(ext["game_id"]),),
            )
            game = cur.fetchone()
        if not game:
            return None
        text = str(game["summary"] or "").strip()
        return text or None

    def get_igdb_summary_translation(
        self, source_hash: str, lang: str
    ) -> str | None:
        h = str(source_hash or "").strip()
        loc = str(lang or "").strip()
        if not h or not loc:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT translated FROM igdb_summary_translations
                WHERE source_hash = %s AND lang = %s
                """,
                (h, loc),
            )
            row = cur.fetchone()
        if not row:
            return None
        text = str(row["translated"] or "").strip()
        return text or None

    def set_igdb_summary_translation(
        self, source_hash: str, lang: str, translated: str
    ) -> None:
        h = str(source_hash or "").strip()
        loc = str(lang or "").strip()
        text = str(translated or "").strip()
        if not h or not loc or not text:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO igdb_summary_translations (source_hash, lang, translated)
                VALUES (%s, %s, %s)
                ON CONFLICT (source_hash, lang) DO UPDATE SET translated = EXCLUDED.translated
                """,
                (h, loc, text),
            )

    def get_ai_game_cover(self, twitch_game_id: str) -> dict[str, Any] | None:
        gid = str(twitch_game_id or "").strip()
        if not gid:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT twitch_game_id, game_name, image_bytes, content_type, model
                FROM ai_game_covers WHERE twitch_game_id = %s
                """,
                (gid,),
            )
            row = cur.fetchone()
        if not row:
            return None
        raw = row["image_bytes"]
        if raw is None:
            return None
        if isinstance(raw, memoryview):
            raw = raw.tobytes()
        return {
            "twitch_game_id": str(row["twitch_game_id"] or ""),
            "game_name": str(row["game_name"] or ""),
            "image_bytes": bytes(raw),
            "content_type": str(row["content_type"] or "image/jpeg"),
            "model": str(row["model"] or ""),
        }

    def upsert_ai_game_cover(
        self,
        twitch_game_id: str,
        *,
        game_name: str,
        image_bytes: bytes,
        content_type: str,
        model: str,
    ) -> None:
        gid = str(twitch_game_id or "").strip()
        raw = bytes(image_bytes or b"")
        if not gid or len(raw) < 256:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                INSERT INTO ai_game_covers (
                    twitch_game_id, game_name, image_bytes, content_type, model
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (twitch_game_id) DO UPDATE SET
                    game_name = EXCLUDED.game_name,
                    image_bytes = EXCLUDED.image_bytes,
                    content_type = EXCLUDED.content_type,
                    model = EXCLUDED.model,
                    created_at = NOW()
                """,
                (
                    gid,
                    str(game_name or "").strip(),
                    raw,
                    str(content_type or "image/jpeg").strip() or "image/jpeg",
                    str(model or "").strip(),
                ),
            )

    def igdb_store_links_for_twitch(self, twitch_uid: str) -> dict[str, str | None]:
        """Helix category id → IGDB slug + Steam app id (local dumps)."""
        uid = str(twitch_uid or "").strip()
        out: dict[str, str | None] = {"slug": None, "steam_app_id": None}
        if not uid:
            return out
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = %s",
                (uid,),
            )
            ext = cur.fetchone()
            if not ext:
                return out
            game_id = int(ext["game_id"])
            cur.execute(
                "SELECT slug FROM igdb_games WHERE id = %s",
                (game_id,),
            )
            game = cur.fetchone()
            if game:
                slug = str(game["slug"] or "").strip().lower()
                if slug:
                    out["slug"] = slug
            cur.execute(
                """
                SELECT steam_uid FROM igdb_external_steam
                WHERE game_id = %s
                ORDER BY LENGTH(steam_uid) ASC, steam_uid ASC
                LIMIT 1
                """,
                (game_id,),
            )
            steam = cur.fetchone()
            if steam:
                app_id = str(steam["steam_uid"] or "").strip()
                if app_id.isdigit():
                    out["steam_app_id"] = app_id
        return out

    def igdb_steam_app_id_for_game(self, game_id: int) -> str | None:
        """Steam App ID for an IGDB game (shortest uid preferred)."""
        try:
            gid = int(game_id)
        except (TypeError, ValueError):
            return None
        if gid <= 0:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT steam_uid FROM igdb_external_steam
                WHERE game_id = %s
                ORDER BY LENGTH(steam_uid) ASC, steam_uid ASC
                LIMIT 1
                """,
                (gid,),
            )
            steam = cur.fetchone()
        if not steam:
            return None
        app_id = str(steam["steam_uid"] or "").strip()
        return app_id if app_id.isdigit() else None

    def igdb_game_id_for_steam_app(self, steam_app_id: str | int) -> int | None:
        """IGDB game id for a Steam App ID."""
        aid = str(steam_app_id or "").strip()
        if not aid.isdigit():
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT game_id FROM igdb_external_steam
                WHERE steam_uid = %s
                ORDER BY game_id ASC
                LIMIT 1
                """,
                (aid,),
            )
            row = cur.fetchone()
        if not row:
            return None
        try:
            gid = int(row["game_id"])
        except (TypeError, ValueError):
            return None
        return gid if gid > 0 else None

    @staticmethod
    def _igdb_game_row(r: Any) -> dict[str, Any]:
        return {
            "id": int(r["id"]),
            "name": str(r["name"]),
            "first_release_date": (
                int(r["first_release_date"])
                if r["first_release_date"] is not None
                else None
            ),
            "cover_id": int(r["cover_id"]) if r["cover_id"] is not None else None,
            "summary": str(r["summary"] or "").strip(),
        }

    def igdb_search_games_by_name(
        self, query: str, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        from search_normalize import (
            expand_search_token_sets,
            name_matches_any_token_set,
            rank_igdb_game_hit,
        )

        token_sets = expand_search_token_sets(query)
        if not token_sets:
            return []
        lim = max(1, min(100, int(limit)))
        q_exact = (query or "").strip()
        pool_cap = max(120, lim)
        with self._conn() as conn:
            cur = self._cursor(conn)
            # Exact title hits first (all of them, up to 20) so duplicate names
            # like several "The Cube" are not truncated by LIMIT before Mundfish.
            cur.execute(
                """
                SELECT id, name, first_release_date, cover_id, summary,
                       total_rating_count
                FROM igdb_games
                WHERE lower(name) = lower(%s)
                ORDER BY lower(name) ASC, id ASC
                LIMIT 20
                """,
                (q_exact,),
            )
            exact = [self._igdb_game_row(r) for r in cur.fetchall()]
            if len(exact) >= lim:
                return exact
            exclude = {int(g["id"]) for g in exact}
            by_id: dict[int, dict[str, Any]] = {}
            for tokens in token_sets:
                where = " AND ".join(["name ILIKE %s"] * len(tokens))
                params: list[Any] = [f"%{t}%" for t in tokens]
                if exclude:
                    where += f" AND id NOT IN ({','.join(['%s'] * len(exclude))})"
                    params.extend(sorted(exclude))
                params.append(pool_cap)
                cur.execute(
                    f"""
                    SELECT id, name, first_release_date, cover_id, summary,
                           total_rating_count
                    FROM igdb_games
                    WHERE {where}
                    LIMIT %s
                    """,
                    params,
                )
                for r in cur.fetchall():
                    gid = int(r["id"])
                    if gid in by_id or gid in exclude:
                        continue
                    name = str(r["name"] or "")
                    if not name_matches_any_token_set(name, token_sets):
                        continue
                    by_id[gid] = {
                        **self._igdb_game_row(r),
                        "total_rating_count": int(r["total_rating_count"] or 0),
                        "first_release_date": (
                            int(r["first_release_date"])
                            if r["first_release_date"] is not None
                            else None
                        ),
                    }
        fuzzy = list(by_id.values())
        fuzzy.sort(key=lambda g: rank_igdb_game_hit(g, query=q_exact, token_sets=token_sets))
        out = exact + fuzzy[: max(0, lim - len(exact))]
        for g in out:
            g.pop("total_rating_count", None)
        return out

    def igdb_upsert_api_games(self, games: list[dict[str, Any]]) -> None:
        """Cache live-API game hits into dump tables (no deletes)."""
        game_rows: list[tuple] = []
        cover_rows: list[tuple] = []
        for g in games or []:
            try:
                gid = int(g.get("id") or 0)
            except (TypeError, ValueError):
                continue
            name = str(g.get("name") or "").strip()
            if gid <= 0 or not name:
                continue
            frd = g.get("first_release_date")
            try:
                first_release = int(frd) if frd is not None else None
            except (TypeError, ValueError):
                first_release = None
            cover_id = g.get("cover_id")
            try:
                cover_id_i = int(cover_id) if cover_id is not None else None
            except (TypeError, ValueError):
                cover_id_i = None
            slug = str(g.get("slug") or "").strip()
            summary = str(g.get("summary") or "").strip()
            game_rows.append((gid, name, first_release, cover_id_i, summary, slug))
            image_id = str(g.get("cover_image_id") or "").strip()
            if cover_id_i and image_id:
                cover_rows.append((cover_id_i, gid, image_id))
        if not game_rows:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.executemany(
                """
                INSERT INTO igdb_games (
                    id, name, first_release_date, cover_id, summary, slug
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    name = EXCLUDED.name,
                    first_release_date = COALESCE(
                        EXCLUDED.first_release_date, igdb_games.first_release_date
                    ),
                    cover_id = COALESCE(EXCLUDED.cover_id, igdb_games.cover_id),
                    summary = CASE
                        WHEN EXCLUDED.summary != '' THEN EXCLUDED.summary
                        ELSE igdb_games.summary
                    END,
                    slug = CASE
                        WHEN EXCLUDED.slug != '' THEN EXCLUDED.slug
                        ELSE igdb_games.slug
                    END
                """,
                game_rows,
            )
            if cover_rows:
                cur.executemany(
                    """
                    INSERT INTO igdb_covers (id, game_id, image_id)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        game_id = EXCLUDED.game_id,
                        image_id = EXCLUDED.image_id
                    """,
                    cover_rows,
                )
            conn.commit()

    def igdb_upsert_api_release_dates(self, rows: list[dict[str, Any]]) -> None:
        """Cache live-API release_dates (+ platform names) without deletes."""
        date_rows: list[tuple] = []
        platforms: dict[int, str] = {}
        for r in rows or []:
            try:
                rid = int(r.get("id") or 0)
                gid = int(r.get("game_id") or 0)
                date = int(r["date"]) if r.get("date") is not None else None
            except (TypeError, ValueError, KeyError):
                continue
            if rid <= 0 or gid <= 0 or date is None:
                continue
            try:
                platform_id = int(r.get("platform_id") or 0)
            except (TypeError, ValueError):
                platform_id = 0
            human = str(r.get("human") or "").strip()
            date_rows.append((rid, gid, platform_id, date, human))
            pname = str(r.get("platform_name") or "").strip()
            if platform_id > 0 and pname:
                platforms[platform_id] = pname
        if not date_rows:
            return
        with self._conn() as conn:
            cur = self._cursor(conn)
            if platforms:
                cur.executemany(
                    """
                    INSERT INTO igdb_platforms (id, name) VALUES (%s, %s)
                    ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
                    """,
                    list(platforms.items()),
                )
            cur.executemany(
                """
                INSERT INTO igdb_release_dates
                    (id, game_id, platform_id, date, human)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    game_id = EXCLUDED.game_id,
                    platform_id = EXCLUDED.platform_id,
                    date = EXCLUDED.date,
                    human = EXCLUDED.human
                """,
                date_rows,
            )
            conn.commit()

    def igdb_twitch_uids_for_game(self, game_id: int) -> list[str]:
        """Twitch category ids for an IGDB game; editions fall back to version_parent."""
        gid = int(game_id or 0)
        if gid <= 0:
            return []

        def _uids(cur, target: int) -> list[str]:
            cur.execute(
                """
                SELECT twitch_uid FROM igdb_external_twitch
                WHERE game_id = %s
                ORDER BY twitch_uid
                """,
                (target,),
            )
            return [
                str(r["twitch_uid"]).strip()
                for r in cur.fetchall()
                if str(r["twitch_uid"] or "").strip()
            ]

        with self._conn() as conn:
            cur = self._cursor(conn)
            uids = _uids(cur, gid)
            if uids:
                return uids
            cur.execute(
                "SELECT version_parent FROM igdb_games WHERE id = %s",
                (gid,),
            )
            row = cur.fetchone()
            try:
                parent = int(row["version_parent"] or 0) if row else 0
            except (TypeError, ValueError, KeyError):
                parent = 0
            if parent <= 0 or parent == gid:
                return []
            return _uids(cur, parent)

    def igdb_company_labels_for_games(
        self, game_ids: list[int]
    ) -> dict[int, str]:
        """Publisher name per game, else developer (search-hit disambiguation)."""
        ids = sorted({int(g) for g in game_ids if int(g or 0) > 0})
        if not ids:
            return {}
        placeholders = ",".join(["%s"] * len(ids))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT i.game_id, c.name, i.is_publisher, i.is_developer
                FROM igdb_involved i
                JOIN igdb_companies c ON c.id = i.company_id
                WHERE i.game_id IN ({placeholders})
                  AND (i.is_publisher IS TRUE OR i.is_developer IS TRUE)
                  AND TRIM(c.name) != ''
                ORDER BY i.game_id ASC,
                         i.is_publisher DESC,
                         LOWER(c.name) ASC
                """,
                ids,
            )
            rows = cur.fetchall()
        out: dict[int, str] = {}
        for r in rows:
            gid = int(r["game_id"])
            if gid not in out:
                out[gid] = str(r["name"]).strip()
        return out

    def igdb_publisher_developer_names(self, game_id: int) -> tuple[str, str]:
        gid = int(game_id or 0)
        if gid <= 0:
            return ("", "")
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT c.name, i.is_publisher, i.is_developer
                FROM igdb_involved i
                JOIN igdb_companies c ON c.id = i.company_id
                WHERE i.game_id = %s
                  AND (i.is_publisher IS TRUE OR i.is_developer IS TRUE)
                  AND TRIM(c.name) != ''
                ORDER BY i.is_publisher DESC, LOWER(c.name) ASC
                """,
                (gid,),
            )
            rows = cur.fetchall()
        pubs: list[str] = []
        devs: list[str] = []
        for r in rows:
            name = str(r["name"] or "").strip()
            if not name:
                continue
            if bool(r["is_publisher"]) and name not in pubs:
                pubs.append(name)
            if bool(r["is_developer"]) and name not in devs:
                devs.append(name)
        return (", ".join(pubs), ", ".join(devs))

    def igdb_genre_names_for_game(self, game_id: int) -> list[str]:
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT genres FROM igdb_games WHERE id = %s",
                (gid,),
            )
            game = cur.fetchone()
            if not game:
                return []
            ids = [
                int(x)
                for x in str(game["genres"] or "").split(",")
                if x.strip().isdigit()
            ]
            if not ids:
                return []
            placeholders = ",".join(["%s"] * len(ids))
            cur.execute(
                f"""
                SELECT name FROM igdb_genres
                WHERE id IN ({placeholders}) AND TRIM(name) != ''
                ORDER BY LOWER(name) ASC
                """,
                ids,
            )
            rows = cur.fetchall()
        out: list[str] = []
        for r in rows:
            name = str(r["name"] or "").strip()
            if name and name not in out:
                out.append(name)
        return out

    def igdb_company_labels_for_twitch_uids(
        self, twitch_uids: list[str]
    ) -> dict[str, str]:
        """Publisher (else developer) label keyed by Twitch category id."""
        uids = sorted({str(u).strip() for u in twitch_uids if str(u or "").strip()})
        if not uids:
            return {}
        placeholders = ",".join(["%s"] * len(uids))
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                f"""
                SELECT e.twitch_uid, c.name, i.is_publisher, i.is_developer
                FROM igdb_external_twitch e
                JOIN igdb_involved i ON i.game_id = e.game_id
                JOIN igdb_companies c ON c.id = i.company_id
                WHERE e.twitch_uid IN ({placeholders})
                  AND (i.is_publisher IS TRUE OR i.is_developer IS TRUE)
                  AND TRIM(c.name) != ''
                ORDER BY e.twitch_uid ASC,
                         i.is_publisher DESC,
                         LOWER(c.name) ASC
                """,
                uids,
            )
            rows = cur.fetchall()
        out: dict[str, str] = {}
        for r in rows:
            uid = str(r["twitch_uid"]).strip()
            if uid and uid not in out:
                out[uid] = str(r["name"]).strip()
        return out

    def igdb_game_by_id(self, game_id: int) -> dict[str, Any] | None:
        gid = int(game_id or 0)
        if gid <= 0:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT id, name, slug, first_release_date, cover_id, summary
                FROM igdb_games WHERE id = %s
                """,
                (gid,),
            )
            r = cur.fetchone()
        if not r:
            return None
        return {
            "id": int(r["id"]),
            "name": str(r["name"]),
            "slug": str(r["slug"] or "").strip() or None,
            "first_release_date": (
                int(r["first_release_date"])
                if r["first_release_date"] is not None
                else None
            ),
            "cover_id": int(r["cover_id"]) if r["cover_id"] is not None else None,
            "summary": str(r["summary"] or "").strip(),
        }

    def igdb_cover_image_id_for_game(self, game_id: int) -> str | None:
        gid = int(game_id or 0)
        if gid <= 0:
            return None
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                "SELECT cover_id FROM igdb_games WHERE id = %s",
                (gid,),
            )
            game = cur.fetchone()
            cover_id = (
                int(game["cover_id"]) if game and game["cover_id"] is not None else None
            )
            if cover_id:
                cur.execute(
                    "SELECT image_id FROM igdb_covers WHERE id = %s",
                    (cover_id,),
                )
                row = cur.fetchone()
                if row and row["image_id"]:
                    return str(row["image_id"]).strip() or None
            cur.execute(
                """
                SELECT image_id FROM igdb_covers
                WHERE game_id = %s AND BTRIM(image_id) != ''
                LIMIT 1
                """,
                (gid,),
            )
            row = cur.fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
            cur.execute(
                """
                SELECT image_id FROM igdb_artworks
                WHERE game_id = %s AND BTRIM(image_id) != ''
                LIMIT 1
                """,
                (gid,),
            )
            row = cur.fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
        return None

    def igdb_release_dates_for_game(self, game_id: int) -> list[dict[str, Any]]:
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT rd.id, rd.game_id, rd.platform_id, rd.date, rd.human,
                       COALESCE(p.name, '') AS platform_name
                FROM igdb_release_dates rd
                LEFT JOIN igdb_platforms p ON p.id = rd.platform_id
                WHERE rd.game_id = %s AND rd.date IS NOT NULL
                ORDER BY rd.date ASC, platform_name ASC
                """,
                (gid,),
            )
            rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            pid = int(r["platform_id"] or 0)
            pname = str(r["platform_name"] or "").strip()
            if not pname and pid:
                pname = f"#{pid}"
            out.append(
                {
                    "id": int(r["id"]),
                    "game_id": int(r["game_id"]),
                    "platform_id": pid,
                    "platform_name": pname or "—",
                    "date": int(r["date"]),
                    "human": str(r["human"] or "").strip(),
                }
            )
        return out

    def get_release_watch_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(release_watch_prefs, '') != ''
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_giveaway_watch_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(giveaway_watch_prefs, '') != ''
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        return [_row_to_sub(r) for r in rows]

    def igdb_platforms_for_game(self, game_id: int) -> list[dict[str, Any]]:
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        with self._conn() as conn:
            cur = self._cursor(conn)
            cur.execute(
                """
                SELECT DISTINCT rd.platform_id,
                       COALESCE(p.name, '') AS platform_name
                FROM igdb_release_dates rd
                LEFT JOIN igdb_platforms p ON p.id = rd.platform_id
                WHERE rd.game_id = %s
                ORDER BY platform_name ASC
                """,
                (gid,),
            )
            rows = cur.fetchall()
        out: list[dict[str, Any]] = []
        seen: set[int] = set()
        for r in rows:
            pid = int(r["platform_id"] or 0)
            if pid <= 0 or pid in seen:
                continue
            seen.add(pid)
            pname = str(r["platform_name"] or "").strip() or f"#{pid}"
            out.append({"platform_id": pid, "platform_name": pname})
        return out
