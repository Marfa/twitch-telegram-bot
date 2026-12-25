from __future__ import annotations

import json
import logging
import random
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import (
    DEAL_CUT_UNSET,
    WATCH_MAX_FILTERS,
    AlertHistoryEntry,
    BotStats,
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

class SqliteDatabase:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        logger.info("Database: SQLite %s", self.path)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    twitch_username TEXT NOT NULL,
                    twitch_user_id TEXT NOT NULL,
                    message_template TEXT NOT NULL,
                    dest_type TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    thread_id INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_subs_twitch_user_id
                ON subscriptions(twitch_user_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_subs_owner_id
                ON subscriptions(owner_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    first_seen TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_usernames (
                    username TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_usernames_user
                ON user_usernames(user_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_display_names (
                    user_id INTEGER PRIMARY KEY,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_display_names_full
                ON user_display_names(full_name)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_publishers (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    granted_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (chat_id, user_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_publishers_granted_by
                ON chat_publishers(granted_by)
                """
            )
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(subscriptions)")}
        if "delete_previous" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN delete_previous INTEGER NOT NULL DEFAULT 0"
            )
        if "last_message_id" not in cols:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN last_message_id INTEGER")
        if "last_companion_message_id" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN last_companion_message_id INTEGER"
            )
        if "last_message_at" not in cols:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN last_message_at TEXT")
        if "disable_link_preview" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN disable_link_preview INTEGER NOT NULL DEFAULT 0"
            )
        if "disable_notification" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN disable_notification INTEGER NOT NULL DEFAULT 0"
            )
        if "manual_template" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN manual_template INTEGER NOT NULL DEFAULT 0"
            )
        if "manual_alert_text" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN manual_alert_text TEXT NOT NULL DEFAULT ''"
            )
        if "manual_alert_stream_id" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN manual_alert_stream_id TEXT NOT NULL DEFAULT ''"
            )
        if "end_stream_stats" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN end_stream_stats INTEGER NOT NULL DEFAULT 0"
            )
        if "delay_minutes" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN delay_minutes INTEGER NOT NULL DEFAULT 0"
            )
        if "suppress_repeat_minutes" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN suppress_repeat_minutes INTEGER NOT NULL DEFAULT 0"
            )
        if "notify_cooldown_until" not in cols:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN notify_cooldown_until TEXT")
        if "notify_delete_fail" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_delete_fail INTEGER NOT NULL DEFAULT 0"
            )
        if "ignore_keywords" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN ignore_keywords TEXT NOT NULL DEFAULT ''"
            )
        if "use_global_ignore" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN use_global_ignore "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "category_filter" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN category_filter TEXT NOT NULL DEFAULT ''"
            )
        if "image_file_id" not in cols:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN image_file_id TEXT")
        if "image_position" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN image_position TEXT NOT NULL DEFAULT ''"
            )
        if "from_twitch_sync" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN from_twitch_sync INTEGER NOT NULL DEFAULT 0"
            )
        if "paused_for_reauth" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN paused_for_reauth "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "from_watch_suggest" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN from_watch_suggest INTEGER NOT NULL DEFAULT 0"
            )
        if "sync_user_edited" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN sync_user_edited INTEGER NOT NULL DEFAULT 0"
            )
        if "category_watch_prefs" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN category_watch_prefs TEXT NOT NULL DEFAULT ''"
            )
        if "category_watch_live_ids" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN category_watch_live_ids TEXT NOT NULL DEFAULT ''"
            )
        if "category_watch_primed" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN category_watch_primed INTEGER NOT NULL DEFAULT 0"
            )
        if "schedule_reminder_minutes" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN schedule_reminder_minutes "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "last_schedule_reminder_segment_id" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN last_schedule_reminder_segment_id TEXT"
            )
        if "schedule_reminder_configured" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN schedule_reminder_configured "
                "INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                """
                UPDATE subscriptions
                SET schedule_reminder_configured = 1
                WHERE schedule_reminder_minutes > 0
                """
            )
        if "notify_on_live" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_on_live INTEGER NOT NULL DEFAULT 1"
            )
        if "notify_on_end" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_on_end INTEGER NOT NULL DEFAULT 0"
            )
        if "notify_on_category_change" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_on_category_change "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "notify_on_collab" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_on_collab "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "collab_message_template" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN collab_message_template "
                "TEXT NOT NULL DEFAULT ''"
            )
            # Separate collab template required; clear any prior flag-only enable.
            conn.execute(
                "UPDATE subscriptions SET notify_on_collab = 0 "
                "WHERE COALESCE(notify_on_collab, 0) = 1"
            )
        if "collab_edit_previous" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN collab_edit_previous "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "delete_other_alerts" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN delete_other_alerts "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "is_demo" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN is_demo INTEGER NOT NULL DEFAULT 0"
            )
        if "trial_paused" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN trial_paused INTEGER NOT NULL DEFAULT 0"
            )
        if "delivery_paused" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN delivery_paused INTEGER NOT NULL DEFAULT 0"
            )
        if "strip_name_mentions" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN strip_name_mentions "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "attach_chat_button" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN attach_chat_button "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "attach_live_remind_button" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN attach_live_remind_button "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "notify_on_schedule_cancel" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_on_schedule_cancel "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "schedule_cancel_template" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN schedule_cancel_template "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "schedule_cancel_notified_days" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN schedule_cancel_notified_days "
                "TEXT NOT NULL DEFAULT '[]'"
            )
        if "custom_buttons" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN custom_buttons "
                "TEXT NOT NULL DEFAULT '[]'"
            )
        if "multistream_channels" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN multistream_channels "
                "TEXT NOT NULL DEFAULT '[]'"
            )
        if "button_style" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN button_style "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "pin_message" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN pin_message "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "use_stream_defaults" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN use_stream_defaults "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "repeat_notify_minutes" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN repeat_notify_minutes "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "block_overlap" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN block_overlap "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "block_repeat_when_last" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN block_repeat_when_last "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "schedule_reminder_block_repeats" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN schedule_reminder_block_repeats "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "last_schedule_reminder_day" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN last_schedule_reminder_day TEXT"
            )
        if "pinned_message_id" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN pinned_message_id INTEGER"
            )
        if "top_donations" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN top_donations "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "top_donations_template" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN top_donations_template "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "notify_on_drops" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN notify_on_drops "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "drops_game_id" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN drops_game_id "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "release_watch_prefs" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN release_watch_prefs "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "giveaway_watch_prefs" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN giveaway_watch_prefs "
                "TEXT NOT NULL DEFAULT ''"
            )
        for col, decl in (
            ("faceit_player_id", "TEXT NOT NULL DEFAULT ''"),
            ("faceit_game", "TEXT NOT NULL DEFAULT ''"),
            ("faceit_nickname", "TEXT NOT NULL DEFAULT ''"),
            ("notify_faceit_match_ready", "INTEGER NOT NULL DEFAULT 0"),
            ("notify_faceit_match_finished", "INTEGER NOT NULL DEFAULT 0"),
            ("faceit_match_seen", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in cols:
                conn.execute(
                    f"ALTER TABLE subscriptions ADD COLUMN {col} {decl}"
                )
                cols.add(col)
        if "discord_webhook" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN discord_webhook "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "webhook_url" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN webhook_url "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "webhook_secret" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN webhook_secret "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "stream_platform" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN stream_platform "
                "TEXT NOT NULL DEFAULT 'twitch'"
            )
        if "stream_url" not in cols:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN stream_url "
                "TEXT NOT NULL DEFAULT ''"
            )
        drops_auth_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(drops_auth)")
        }
        if drops_auth_cols and "digest_enabled" not in drops_auth_cols:
            conn.execute(
                "ALTER TABLE drops_auth ADD COLUMN digest_enabled "
                "INTEGER NOT NULL DEFAULT 0"
            )
        drops_auth_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(drops_auth)")
        }
        if drops_auth_cols and "access_token" not in drops_auth_cols:
            conn.execute(
                "ALTER TABLE drops_auth ADD COLUMN access_token "
                "TEXT NOT NULL DEFAULT ''"
            )
        if drops_auth_cols and "access_expires_at" not in drops_auth_cols:
            conn.execute(
                "ALTER TABLE drops_auth ADD COLUMN access_expires_at "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drop_claim_seen (
                owner_id INTEGER NOT NULL,
                drop_id TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, drop_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drop_stream_seen (
                owner_id INTEGER NOT NULL,
                subscription_id INTEGER NOT NULL,
                stream_id TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, subscription_id, stream_id)
            )
            """
        )
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "locale" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN locale TEXT")
        if "receive_bot_updates" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN receive_bot_updates INTEGER NOT NULL DEFAULT 1"
            )
        if "receive_availability_updates" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN receive_availability_updates INTEGER NOT NULL DEFAULT 1"
            )
        if "receive_other_updates" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN receive_other_updates INTEGER NOT NULL DEFAULT 1"
            )
        if "receive_promo_updates" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN receive_promo_updates INTEGER NOT NULL DEFAULT 1"
            )
        if "receive_sync_updates" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN receive_sync_updates INTEGER NOT NULL DEFAULT 1"
            )
        if "receive_beta_updates" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN receive_beta_updates INTEGER NOT NULL DEFAULT 0"
            )
        if "hide_streamer_telegram_all" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN hide_streamer_telegram_all "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "bot_blocked" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN bot_blocked INTEGER NOT NULL DEFAULT 0"
            )
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "bot_blocked_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN bot_blocked_at INTEGER")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_users_bot_blocked_at
            ON users(bot_blocked_at)
            """
        )
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "welcome_demo_due_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN welcome_demo_due_at INTEGER")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_users_welcome_demo_due_at
            ON users(welcome_demo_due_at)
            """
        )
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "last_interaction_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_interaction_at INTEGER")
            conn.execute(
                """
                UPDATE users
                SET last_interaction_at = CAST(strftime('%s', first_seen) AS INTEGER)
                WHERE last_interaction_at IS NULL
                  AND first_seen IS NOT NULL
                """
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_users_last_interaction_at
            ON users(last_interaction_at)
            """
        )
        if "saved_schedule_hour" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN saved_schedule_hour INTEGER")
        if "saved_schedule_minute" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN saved_schedule_minute INTEGER")
        if "schedule_utc_offset_minutes" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN schedule_utc_offset_minutes INTEGER"
            )
        if "vacation_auto_exit_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN vacation_auto_exit_at TEXT")
        if "vacation_ends_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN vacation_ends_at TEXT")
        if "schedule_twitch_user_id" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN schedule_twitch_user_id TEXT NOT NULL DEFAULT ''"
            )
        if "deferred_schedule_publish_json" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN deferred_schedule_publish_json "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "deferred_schedule_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN deferred_schedule_at TEXT")
        if "watch_prefs" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN watch_prefs TEXT NOT NULL DEFAULT ''")
        if "global_ignore_keywords" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN global_ignore_keywords "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "stream_alert_defaults" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN stream_alert_defaults "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "global_ignore_igdb" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN global_ignore_igdb "
                "TEXT NOT NULL DEFAULT '[]'"
            )
        if "premium_permanent" not in user_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_permanent INTEGER NOT NULL DEFAULT 0"
            )
            # Grandfather everyone who already used the bot before Premium existed.
            conn.execute("UPDATE users SET premium_permanent = 1")
            conn.execute(
                """
                INSERT OR IGNORE INTO users (user_id, premium_permanent)
                SELECT DISTINCT owner_id, 1 FROM subscriptions
                """
            )
        for col, decl in (
            ("premium_stars_charge_id", "TEXT NOT NULL DEFAULT ''"),
            ("premium_stars_until", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_stars_canceled", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_twitch_user_id", "TEXT NOT NULL DEFAULT ''"),
            ("premium_twitch_refresh", "TEXT NOT NULL DEFAULT ''"),
            ("premium_twitch_active", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_twitch_checked_at", "TEXT"),
            ("premium_stars_paid_at", "TEXT"),
            ("referred_by", "INTEGER"),
            ("start_arg", "TEXT NOT NULL DEFAULT ''"),
            ("premium_trial_until", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_trial_used", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_features", "TEXT NOT NULL DEFAULT ''"),
            ("premium_refund_surcharge", "TEXT NOT NULL DEFAULT ''"),
            ("premium_attr_source", "TEXT NOT NULL DEFAULT ''"),
            ("premium_attr_feature", "TEXT NOT NULL DEFAULT ''"),
            ("premium_attr_at", "INTEGER NOT NULL DEFAULT 0"),
            ("advanced_mode", "INTEGER"),
            ("message_draft", "INTEGER"),
            # New users get topics on via upsert_user INSERT; existing rows keep 0.
            ("topics_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("topics_intro_sent", "INTEGER NOT NULL DEFAULT 1"),
            ("notifications_paused_until", "INTEGER NOT NULL DEFAULT 0"),
            ("template_typo_notice_sent", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_label_enabled", "INTEGER NOT NULL DEFAULT 0"),
            # KnockAds: unix time of last successful ad send (at most 1/UTC day).
            ("knockads_last_ad_at", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in {row[1] for row in conn.execute("PRAGMA table_info(users)")}:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_topic_threads (
                user_id INTEGER NOT NULL,
                topic_key TEXT NOT NULL,
                message_thread_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, topic_key)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dm_topic_user_messages (
                chat_id INTEGER NOT NULL,
                thread_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, thread_id, message_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_dm_topic_user_messages_created
            ON dm_topic_user_messages(created_at)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_streamer_topics (
                user_id INTEGER NOT NULL,
                twitch_user_id TEXT NOT NULL,
                twitch_login TEXT NOT NULL DEFAULT '',
                message_thread_id INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                icon_emoji TEXT NOT NULL DEFAULT '',
                icon_custom_emoji_id TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, twitch_user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS referral_credits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER NOT NULL,
                invitee_id INTEGER NOT NULL,
                charge_id TEXT NOT NULL UNIQUE,
                stars_paid INTEGER NOT NULL,
                commission_stars INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS premium_purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                charge_id TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                stars INTEGER NOT NULL DEFAULT 0,
                features TEXT NOT NULL DEFAULT '',
                until_unix INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                source_feature TEXT NOT NULL DEFAULT '',
                paid_at TEXT NOT NULL DEFAULT (datetime('now')),
                digest_sent_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_premium_purchases_digest
            ON premium_purchases(digest_sent_at)
            """
        )
        pp_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(premium_purchases)").fetchall()
        }
        if "is_renewal" not in pp_cols:
            conn.execute(
                "ALTER TABLE premium_purchases ADD COLUMN is_renewal "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "user_refund" not in pp_cols:
            conn.execute(
                "ALTER TABLE premium_purchases ADD COLUMN user_refund "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_referral_credits_referrer
            ON referral_credits(referrer_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS referral_withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                resolved_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_referral_withdrawals_user
            ON referral_withdrawals(user_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_type TEXT NOT NULL,
                text TEXT NOT NULL,
                scheduled_at TEXT NOT NULL,
                sent_at TEXT,
                created_by INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS knockads_creatives (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                payload TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                notified_at INTEGER NOT NULL DEFAULT 0,
                decided_at INTEGER NOT NULL DEFAULT 0,
                decided_by INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS premium_promo_codes (
                code TEXT PRIMARY KEY,
                discount_percent INTEGER NOT NULL,
                valid_from INTEGER NOT NULL,
                valid_until INTEGER NOT NULL,
                excluded_kinds TEXT NOT NULL DEFAULT ''
            )
            """
        )
        promo_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(premium_promo_codes)")
        }
        if "excluded_kinds" not in promo_cols:
            conn.execute(
                "ALTER TABLE premium_promo_codes "
                "ADD COLUMN excluded_kinds TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS premium_promo_redemptions (
                code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                redeemed_at INTEGER NOT NULL,
                charge_id TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (code, user_id)
            )
            """
        )
        # Halloween: 31% off, 24h from 2026-10-31 16:42 UTC; not for lifetime.
        conn.execute(
            """
            INSERT OR IGNORE INTO premium_promo_codes
                (code, discount_percent, valid_from, valid_until, excluded_kinds)
            VALUES ('halloween', 31, 1793464923, 1793551323, 'life,gift_life')
            """
        )
        conn.execute(
            """
            UPDATE premium_promo_codes
            SET excluded_kinds = 'life,gift_life'
            WHERE code = 'halloween'
              AND COALESCE(excluded_kinds, '') = ''
            """
        )
        # 1111: 11% off, 24h from 2026-11-11 15:49 UTC; not for lifetime.
        conn.execute(
            """
            INSERT OR IGNORE INTO premium_promo_codes
                (code, discount_percent, valid_from, valid_until, excluded_kinds)
            VALUES ('1111', 11, 1794412181, 1794498581, 'life,gift_life')
            """
        )
        sb_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(scheduled_broadcasts)")
        }
        if "recipient_ids" not in sb_cols:
            conn.execute(
                "ALTER TABLE scheduled_broadcasts "
                "ADD COLUMN recipient_ids TEXT NOT NULL DEFAULT ''"
            )
        if "sent_utc_offsets" not in sb_cols:
            conn.execute(
                "ALTER TABLE scheduled_broadcasts "
                "ADD COLUMN sent_utc_offsets TEXT NOT NULL DEFAULT ''"
            )
        if "sent_count" not in sb_cols:
            conn.execute(
                "ALTER TABLE scheduled_broadcasts "
                "ADD COLUMN sent_count INTEGER NOT NULL DEFAULT 0"
            )
        if "pin_message" not in sb_cols:
            conn.execute(
                "ALTER TABLE scheduled_broadcasts "
                "ADD COLUMN pin_message INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS broadcast_deliveries (
                broadcast_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (broadcast_id, user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS broadcast_feedback (
                broadcast_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                vote INTEGER NOT NULL CHECK (vote IN (1, -1)),
                PRIMARY KEY (broadcast_id, user_id)
            )
            """
        )
        conn.execute("DROP TABLE IF EXISTS lucky_templates")
        # Legacy Render/Aiven status RSS dedupe — removed after VPS migration.
        conn.execute("DROP TABLE IF EXISTS render_status_seen")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS twitch_sync (
                owner_id INTEGER PRIMARY KEY,
                twitch_user_id TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                period_days INTEGER NOT NULL,
                next_sync_at TEXT NOT NULL,
                last_sync_at TEXT
            )
            """
        )
        ts_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(twitch_sync)").fetchall()
        }
        if "needs_reauth" not in ts_cols:
            conn.execute(
                "ALTER TABLE twitch_sync ADD COLUMN needs_reauth "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS steam_sync (
                owner_id INTEGER PRIMARY KEY,
                steam_id TEXT NOT NULL,
                period_days INTEGER NOT NULL,
                next_sync_at TEXT NOT NULL,
                last_sync_at TEXT,
                sync_giveaways INTEGER NOT NULL DEFAULT 0,
                sync_releases INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        user_cols2 = {
            r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "premium_twitch_needs_reauth" not in user_cols2:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_twitch_needs_reauth "
                "INTEGER NOT NULL DEFAULT 0"
            )
        user_cols3 = {
            r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "twitch_reauth_notified_at" not in user_cols3:
            conn.execute(
                "ALTER TABLE users ADD COLUMN twitch_reauth_notified_at TEXT"
            )
        user_cols4 = {
            r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "premium_twitch_grace_until" not in user_cols4:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_twitch_grace_until "
                "INTEGER NOT NULL DEFAULT 0"
            )
        user_cols5 = {
            r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "premium_stars_grace_until" not in user_cols5:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_stars_grace_until "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "premium_stars_pay_reminded_until" not in user_cols5:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_stars_pay_reminded_until "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "premium_feat_pay_reminded" not in user_cols5:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_feat_pay_reminded "
                "TEXT NOT NULL DEFAULT '{}'"
            )
        user_cols6 = {
            r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "premium_trial_offer_sent" not in user_cols6:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_trial_offer_sent "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "premium_pay_started_at" not in user_cols6:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_pay_started_at "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "premium_pay_started_kind" not in user_cols6:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_pay_started_kind "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "premium_pay_abandon_reminded" not in user_cols6:
            conn.execute(
                "ALTER TABLE users ADD COLUMN premium_pay_abandon_reminded "
                "INTEGER NOT NULL DEFAULT 0"
            )
        user_cols6 = {
            r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "engagement_nudge_day" not in user_cols6:
            conn.execute("ALTER TABLE users ADD COLUMN engagement_nudge_day TEXT")
        if "wizard_draft_remind_due_at" not in user_cols6:
            conn.execute(
                "ALTER TABLE users ADD COLUMN wizard_draft_remind_due_at INTEGER"
            )
        if "wizard_draft_reminded" not in user_cols6:
            conn.execute(
                "ALTER TABLE users ADD COLUMN wizard_draft_reminded "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_users_wizard_draft_remind_due_at
            ON users(wizard_draft_remind_due_at)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS whisper_alerts (
                owner_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                refresh_token TEXT NOT NULL DEFAULT '',
                eventsub_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        wa_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(whisper_alerts)").fetchall()
        }
        if "paused_for_reauth" not in wa_cols:
            conn.execute(
                "ALTER TABLE whisper_alerts ADD COLUMN paused_for_reauth "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_whisper_alerts_twitch_user
            ON whisper_alerts(twitch_user_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS collab_alerts (
                owner_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                refresh_token TEXT NOT NULL DEFAULT '',
                eventsub_id TEXT NOT NULL DEFAULT '',
                paused_for_reauth INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_collab_alerts_twitch_user
            ON collab_alerts(twitch_user_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS collab_guest_seen (
                session_id TEXT NOT NULL,
                guest_user_id TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                PRIMARY KEY (session_id, guest_user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS follow_monitor (
                owner_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                refresh_token TEXT NOT NULL DEFAULT '',
                next_sync_at TEXT,
                last_sync_at TEXT,
                needs_reauth INTEGER NOT NULL DEFAULT 0,
                baseline_done INTEGER NOT NULL DEFAULT 0,
                notify_follow INTEGER NOT NULL DEFAULT 0,
                notify_unfollow INTEGER NOT NULL DEFAULT 0,
                notify_live INTEGER NOT NULL DEFAULT 0,
                eventsub_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        fm_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(follow_monitor)").fetchall()
        }
        if "notify_follow" not in fm_cols:
            conn.execute(
                "ALTER TABLE follow_monitor ADD COLUMN notify_follow "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "notify_unfollow" not in fm_cols:
            conn.execute(
                "ALTER TABLE follow_monitor ADD COLUMN notify_unfollow "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "notify_live" not in fm_cols:
            conn.execute(
                "ALTER TABLE follow_monitor ADD COLUMN notify_live "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "eventsub_id" not in fm_cols:
            conn.execute(
                "ALTER TABLE follow_monitor ADD COLUMN eventsub_id "
                "TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS follow_monitor_followers (
                owner_id INTEGER NOT NULL,
                twitch_user_id TEXT NOT NULL,
                login TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                followed_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (owner_id, twitch_user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_follow_monitor_followers_login
            ON follow_monitor_followers(owner_id, login)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS follow_monitor_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                login TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                detected_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_follow_monitor_events_owner
            ON follow_monitor_events(owner_id, event_type, detected_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_stats_track (
                owner_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                linked_at TEXT,
                last_sample_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_stats_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                sampled_at TEXT NOT NULL,
                viewer_count INTEGER NOT NULL DEFAULT 0,
                game_id TEXT NOT NULL DEFAULT '',
                game_name TEXT NOT NULL DEFAULT '',
                stream_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_channel_stats_samples_owner
            ON channel_stats_samples(owner_id, sampled_at)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stream_category_marks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                login TEXT NOT NULL DEFAULT '',
                stream_id TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT '',
                game_id TEXT NOT NULL DEFAULT '',
                game_name TEXT NOT NULL DEFAULT '',
                prev_game_name TEXT NOT NULL DEFAULT '',
                marked_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_stream_category_marks_stream
            ON stream_category_marks(stream_id, marked_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_stream_category_marks_marked
            ON stream_category_marks(marked_at)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vod_proxy_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                vod_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                token TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL DEFAULT 0,
                expires_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_vod_proxy_links_user
            ON vod_proxy_links(user_id, expires_at)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS max_users (
                max_user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                lang TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS max_destinations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                max_user_id INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT 'dm',
                chat_id INTEGER,
                public_id TEXT NOT NULL UNIQUE,
                webhook_secret TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY (max_user_id) REFERENCES max_users(max_user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_max_destinations_user
            ON max_destinations(max_user_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_max_destinations_chat
            ON max_destinations(chat_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS max_link_codes (
                code TEXT PRIMARY KEY,
                max_user_id INTEGER NOT NULL,
                dest_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                consumed_at TEXT,
                FOREIGN KEY (max_user_id) REFERENCES max_users(max_user_id),
                FOREIGN KEY (dest_id) REFERENCES max_destinations(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS max_delivery_log (
                delivery_id TEXT PRIMARY KEY,
                dest_id INTEGER NOT NULL,
                received_at TEXT NOT NULL,
                FOREIGN KEY (dest_id) REFERENCES max_destinations(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS max_official_channel (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                chat_id INTEGER NOT NULL,
                link TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_auth (
                owner_id INTEGER PRIMARY KEY,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                refresh_token TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audio_watch (
                owner_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                dest TEXT NOT NULL DEFAULT 'telegram',
                pair_hash TEXT NOT NULL DEFAULT '',
                pair_token TEXT NOT NULL DEFAULT '',
                last_problem TEXT NOT NULL DEFAULT '',
                last_seen_at INTEGER NOT NULL DEFAULT 0,
                agent_status TEXT NOT NULL DEFAULT '',
                alert_message_ids TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_audio_watch_pair_hash
            ON audio_watch(pair_hash) WHERE pair_hash <> ''
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drops_auth (
                owner_id INTEGER PRIMARY KEY,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                refresh_token TEXT NOT NULL DEFAULT '',
                digest_enabled INTEGER NOT NULL DEFAULT 0,
                access_token TEXT NOT NULL DEFAULT '',
                access_expires_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS donationalerts_auth (
                owner_id INTEGER PRIMARY KEY,
                da_user_id TEXT NOT NULL DEFAULT '',
                da_code TEXT NOT NULL DEFAULT '',
                refresh_token TEXT NOT NULL DEFAULT '',
                access_token TEXT NOT NULL DEFAULT '',
                access_expires_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drop_campaign_seen (
                owner_id INTEGER NOT NULL,
                campaign_id TEXT NOT NULL,
                subscription_id INTEGER NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, campaign_id, subscription_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drop_claim_seen (
                owner_id INTEGER NOT NULL,
                drop_id TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, drop_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drop_stream_seen (
                owner_id INTEGER NOT NULL,
                subscription_id INTEGER NOT NULL,
                stream_id TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, subscription_id, stream_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS giveaways_prefs (
                owner_id INTEGER PRIMARY KEY,
                stores_json TEXT NOT NULL DEFAULT '[]',
                platforms_json TEXT NOT NULL DEFAULT '[]',
                digest_enabled INTEGER NOT NULL DEFAULT 0,
                first_digest_sent INTEGER NOT NULL DEFAULT 0,
                last_digest_at INTEGER NOT NULL DEFAULT 0,
                deal_cut_min INTEGER,
                last_digest_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS faceit_prefs (
                owner_id INTEGER PRIMARY KEY,
                game TEXT NOT NULL DEFAULT 'cs2',
                digest_enabled INTEGER NOT NULL DEFAULT 0,
                notified_ids_json TEXT NOT NULL DEFAULT '[]',
                last_digest_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        gv_prefs_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(giveaways_prefs)")
        }
        if gv_prefs_cols and "deal_cut_min" not in gv_prefs_cols:
            conn.execute(
                "ALTER TABLE giveaways_prefs ADD COLUMN deal_cut_min INTEGER"
            )
        if gv_prefs_cols and "last_digest_json" not in gv_prefs_cols:
            conn.execute(
                "ALTER TABLE giveaways_prefs "
                "ADD COLUMN last_digest_json TEXT NOT NULL DEFAULT '[]'"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS giveaway_seen (
                owner_id INTEGER NOT NULL,
                source TEXT NOT NULL,
                external_id TEXT NOT NULL,
                seen_at INTEGER NOT NULL,
                PRIMARY KEY (owner_id, source, external_id)
            )
            """
        )
        conn.execute(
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
                igdb_id INTEGER,
                name TEXT NOT NULL DEFAULT '',
                year TEXT NOT NULL DEFAULT '',
                publisher TEXT NOT NULL DEFAULT '',
                developer TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                cover_url TEXT NOT NULL DEFAULT '',
                refreshed_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (source, external_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_send_daily (
                owner_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (owner_id, day)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                subscription_id INTEGER,
                twitch_username TEXT NOT NULL,
                alert_type TEXT NOT NULL,
                message_text TEXT NOT NULL DEFAULT '',
                twitch_user_id TEXT NOT NULL DEFAULT '',
                stream_id TEXT NOT NULL DEFAULT '',
                vod_id TEXT NOT NULL DEFAULT '',
                vod_offset_seconds INTEGER,
                viewed INTEGER NOT NULL DEFAULT 0,
                sent_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        ah_cols = {row[1] for row in conn.execute("PRAGMA table_info(alert_history)")}
        if "message_text" not in ah_cols:
            conn.execute(
                "ALTER TABLE alert_history ADD COLUMN message_text TEXT NOT NULL DEFAULT ''"
            )
        if "twitch_user_id" not in ah_cols:
            conn.execute(
                "ALTER TABLE alert_history ADD COLUMN twitch_user_id TEXT NOT NULL DEFAULT ''"
            )
        if "stream_id" not in ah_cols:
            conn.execute(
                "ALTER TABLE alert_history ADD COLUMN stream_id TEXT NOT NULL DEFAULT ''"
            )
        if "vod_id" not in ah_cols:
            conn.execute(
                "ALTER TABLE alert_history ADD COLUMN vod_id TEXT NOT NULL DEFAULT ''"
            )
        if "vod_offset_seconds" not in ah_cols:
            conn.execute("ALTER TABLE alert_history ADD COLUMN vod_offset_seconds INTEGER")
        if "viewed" not in ah_cols:
            conn.execute(
                "ALTER TABLE alert_history ADD COLUMN viewed INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_alert_history_owner_sent
            ON alert_history(owner_id, sent_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_delivery_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                subscription_id INTEGER,
                dest_type TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER,
                thread_id INTEGER,
                twitch_username TEXT NOT NULL DEFAULT '',
                alert_type TEXT NOT NULL DEFAULT 'live',
                twitch_user_id TEXT NOT NULL DEFAULT '',
                stream_id TEXT NOT NULL DEFAULT '',
                sent_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_subscription_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                prompt_text TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                reject_reason TEXT,
                alert_type TEXT NOT NULL DEFAULT '',
                twitch_login TEXT NOT NULL DEFAULT '',
                dest TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'groq',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_ai_subscription_log_created
            ON ai_subscription_log(created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_ai_subscription_log_user_created
            ON ai_subscription_log(user_id, created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_alert_delivery_log_sent
            ON alert_delivery_log(sent_at DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_alert_delivery_log_owner_sent
            ON alert_delivery_log(owner_id, sent_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deleted_subscriptions_cart (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                is_demo INTEGER NOT NULL DEFAULT 0,
                deleted_at TEXT NOT NULL,
                subscription_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_del_subs_cart_owner_demo_deleted
            ON deleted_subscriptions_cart(owner_id, is_demo, deleted_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_beta_enrollments (
                user_id INTEGER NOT NULL,
                feature_id TEXT NOT NULL,
                enrolled INTEGER NOT NULL DEFAULT 1,
                opted_in_at TEXT NOT NULL DEFAULT (datetime('now')),
                opted_out_at TEXT,
                PRIMARY KEY (user_id, feature_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS beta_feature_announcements (
                feature_id TEXT PRIMARY KEY,
                announced_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )


        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_games (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                version_parent INTEGER,
                first_release_date INTEGER,
                total_rating_count INTEGER NOT NULL DEFAULT 0,
                genres TEXT NOT NULL DEFAULT '',
                game_modes TEXT NOT NULL DEFAULT '',
                cover_id INTEGER,
                summary TEXT NOT NULL DEFAULT '',
                slug TEXT NOT NULL DEFAULT ''
            )
            """
        )
        igdb_game_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(igdb_games)")
        }
        if "summary" not in igdb_game_cols:
            conn.execute(
                "ALTER TABLE igdb_games ADD COLUMN summary TEXT NOT NULL DEFAULT ''"
            )
            # Force games dump re-import so summaries fill after schema bump.
            conn.execute("DELETE FROM igdb_dump_state WHERE endpoint = 'games'")
        if "slug" not in igdb_game_cols:
            conn.execute(
                "ALTER TABLE igdb_games ADD COLUMN slug TEXT NOT NULL DEFAULT ''"
            )
            conn.execute("DELETE FROM igdb_dump_state WHERE endpoint = 'games'")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_games_name ON igdb_games(name COLLATE NOCASE)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_games_release ON igdb_games(first_release_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_games_rating ON igdb_games(total_rating_count)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_companies (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_companies_name ON igdb_companies(name COLLATE NOCASE)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_genres (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_genres_name ON igdb_genres(name COLLATE NOCASE)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_game_modes (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_game_modes_name ON igdb_game_modes(name COLLATE NOCASE)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_external_twitch (
                twitch_uid TEXT PRIMARY KEY,
                game_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_ext_twitch_game ON igdb_external_twitch(game_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_external_steam (
                steam_uid TEXT PRIMARY KEY,
                game_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_ext_steam_game ON igdb_external_steam(game_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_involved (
                game_id INTEGER NOT NULL,
                company_id INTEGER NOT NULL,
                is_developer INTEGER NOT NULL DEFAULT 0,
                is_publisher INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_involved_game ON igdb_involved(game_id)"
        )
        conn.execute(
            """
            DELETE FROM igdb_involved
            WHERE rowid NOT IN (
                SELECT MIN(rowid) FROM igdb_involved
                GROUP BY game_id, company_id
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_igdb_involved_uniq
            ON igdb_involved(game_id, company_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_covers (
                id INTEGER PRIMARY KEY,
                game_id INTEGER,
                image_id TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_covers_game ON igdb_covers(game_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_artworks (
                id INTEGER PRIMARY KEY,
                game_id INTEGER,
                image_id TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_artworks_game ON igdb_artworks(game_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_platforms (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_platforms_name ON igdb_platforms(name COLLATE NOCASE)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_release_dates (
                id INTEGER PRIMARY KEY,
                game_id INTEGER NOT NULL,
                platform_id INTEGER NOT NULL DEFAULT 0,
                date INTEGER NOT NULL,
                human TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_release_dates_game ON igdb_release_dates(game_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_igdb_release_dates_date ON igdb_release_dates(date)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS igdb_dump_state (
                endpoint TEXT PRIMARY KEY,
                dump_updated_at INTEGER NOT NULL DEFAULT 0,
                synced_at INTEGER NOT NULL DEFAULT 0,
                row_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # DeepL cache for IGDB EN summaries → bot locales (not a partner dump).
        conn.execute(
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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_game_covers (
                twitch_game_id TEXT PRIMARY KEY,
                game_name TEXT NOT NULL DEFAULT '',
                image_bytes BLOB NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'image/jpeg',
                model TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        steam_n = conn.execute("SELECT COUNT(*) AS n FROM igdb_external_steam").fetchone()
        if int((steam_n["n"] if steam_n else 0) or 0) <= 0:
            conn.execute(
                "DELETE FROM igdb_dump_state WHERE endpoint = 'external_games'"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stream_poll_snapshot (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schedule_day_snapshot (
                twitch_user_id TEXT PRIMARY KEY,
                days_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS premium_channels (
                twitch_user_id TEXT PRIMARY KEY,
                twitch_login TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                owner_telegram_id INTEGER NOT NULL,
                charge_id TEXT NOT NULL DEFAULT '',
                paid_at TEXT NOT NULL DEFAULT (datetime('now')),
                until_unix INTEGER NOT NULL DEFAULT 0,
                canceled INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        pc_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(premium_channels)").fetchall()
        }
        if "until_unix" not in pc_cols:
            conn.execute(
                "ALTER TABLE premium_channels ADD COLUMN until_unix "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "canceled" not in pc_cols:
            conn.execute(
                "ALTER TABLE premium_channels ADD COLUMN canceled "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "pay_reminded_until" not in pc_cols:
            conn.execute(
                "ALTER TABLE premium_channels ADD COLUMN pay_reminded_until "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_premium_channels_login
            ON premium_channels(twitch_login)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS streamer_telegram_links (
                twitch_login TEXT NOT NULL,
                url TEXT NOT NULL,
                source TEXT NOT NULL,
                chat_id INTEGER,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (twitch_login, url, source)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_streamer_telegram_links_login
            ON streamer_telegram_links(twitch_login)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS streamer_telegram_hidden (
                user_id INTEGER NOT NULL,
                twitch_login TEXT NOT NULL,
                PRIMARY KEY (user_id, twitch_login)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_share_tokens (
                token TEXT PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                source_sub_id INTEGER NOT NULL,
                snapshot_json TEXT NOT NULL,
                purpose TEXT NOT NULL DEFAULT 'share',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        share_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(alert_share_tokens)")
        }
        if "purpose" not in share_cols:
            conn.execute(
                "ALTER TABLE alert_share_tokens ADD COLUMN purpose "
                "TEXT NOT NULL DEFAULT 'share'"
            )
        conn.execute("DROP INDEX IF EXISTS idx_alert_share_tokens_sub")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_share_tokens_sub_purpose
            ON alert_share_tokens(source_sub_id, purpose)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_alert_jobs (
                job_name TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                sub_id INTEGER NOT NULL,
                due_at TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pending_alert_jobs_due
            ON pending_alert_jobs(due_at)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS manual_alert_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                sub_id INTEGER NOT NULL,
                alert_type TEXT NOT NULL DEFAULT 'live',
                is_test INTEGER NOT NULL DEFAULT 0,
                event_key TEXT NOT NULL DEFAULT '',
                stream_snapshot TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        ma_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(manual_alert_requests)")
        }
        if "event_key" not in ma_cols:
            conn.execute(
                "ALTER TABLE manual_alert_requests"
                " ADD COLUMN event_key TEXT NOT NULL DEFAULT ''"
            )
        if "stream_snapshot" not in ma_cols:
            conn.execute(
                "ALTER TABLE manual_alert_requests"
                " ADD COLUMN stream_snapshot TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_manual_alert_requests_owner
            ON manual_alert_requests(owner_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_clips_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                vod_id TEXT NOT NULL,
                vod_title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                peaks_json TEXT NOT NULL DEFAULT '',
                clips_json TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                progress_pct INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_ai_clips_jobs_status
            ON ai_clips_jobs(status, id)
            """
        )
        ai_cols = {row[1] for row in conn.execute("PRAGMA table_info(ai_clips_jobs)")}
        if "progress_pct" not in ai_cols:
            conn.execute(
                "ALTER TABLE ai_clips_jobs ADD COLUMN progress_pct INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            """
            UPDATE ai_clips_jobs
            SET status = 'failed', error = 'duplicate', updated_at = datetime('now')
            WHERE status IN ('queued', 'analyzing', 'creating')
              AND id NOT IN (
                SELECT MIN(id) FROM ai_clips_jobs
                WHERE status IN ('queued', 'analyzing', 'creating')
                GROUP BY owner_id, vod_id
              )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_clips_jobs_active_owner_vod
            ON ai_clips_jobs(owner_id, vod_id)
            WHERE status IN ('queued', 'analyzing', 'creating')
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_clips_auto (
                owner_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                twitch_user_id TEXT NOT NULL DEFAULT '',
                last_vod_id TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS clip_compilation_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                period TEXT NOT NULL,
                status TEXT NOT NULL,
                token TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                progress_pct INTEGER NOT NULL DEFAULT 0,
                expires_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_clip_compilation_jobs_status
            ON clip_compilation_jobs(status, id)
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_clip_compilation_jobs_token
            ON clip_compilation_jobs(token)
            WHERE token != ''
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS premium_gifts (
                token TEXT PRIMARY KEY,
                buyer_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                charge_id TEXT NOT NULL UNIQUE,
                stars INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                image_file_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                recipient_id INTEGER NOT NULL DEFAULT 0,
                until_unix INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                redeemed_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_premium_gifts_charge
            ON premium_gifts(charge_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS unreachable_chats (
                chat_id INTEGER PRIMARY KEY,
                marked_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        # One-shot: digest cooldown UI moves to minutes; former 0 meant default 60m.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_flags (
                name TEXT PRIMARY KEY
            )
            """
        )
        flag = conn.execute(
            "SELECT 1 FROM schema_flags WHERE name = 'digest_cd_minutes_v1'"
        ).fetchone()
        if flag is None:
            conn.execute(
                """
                UPDATE subscriptions
                SET suppress_repeat_minutes = 60
                WHERE suppress_repeat_minutes = 0
                  AND (
                    COALESCE(notify_on_drops, 0) = 1
                    OR COALESCE(category_watch_prefs, '') != ''
                  )
                """
            )
            conn.execute(
                "INSERT INTO schema_flags(name) VALUES ('digest_cd_minutes_v1')"
            )
        # One-shot: delete-fail notice is always on when delete_previous is enabled.
        flag_ndf = conn.execute(
            "SELECT 1 FROM schema_flags WHERE name = 'notify_delete_fail_always_v1'"
        ).fetchone()
        if flag_ndf is None:
            conn.execute(
                """
                UPDATE subscriptions
                SET notify_delete_fail = 1
                WHERE delete_previous = 1 AND notify_delete_fail = 0
                """
            )
            conn.execute(
                "INSERT INTO schema_flags(name) VALUES ('notify_delete_fail_always_v1')"
            )
        # One-shot-ish: drop removed {thumbnail_url} mask from templates and
        # enable the Stream Preview Cover checkbox for affected subscriptions.
        tokens = ("{thumbnail_url}", "{thumb}", "{thumbnail}", "{preview}")
        template_cols = (
            "message_template",
            "schedule_cancel_template",
            "top_donations_template",
            "collab_message_template",
        )
        try:
            rows = conn.execute(
                "SELECT id, message_template, schedule_cancel_template, "
                "top_donations_template, image_file_id FROM subscriptions"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        for row in rows:
            sid = row[0]
            values = list(row[1:4])
            img = row[4]
            affected = False
            new_values = []
            for val in values:
                text = val or ""
                if any(tok in text for tok in tokens):
                    affected = True
                for tok in tokens:
                    text = text.replace(tok, "")
                new_values.append(text)
            if not affected:
                continue
            new_img = img if img else "__stream_preview__"
            conn.execute(
                "UPDATE subscriptions SET message_template=?, "
                "schedule_cancel_template=?, top_donations_template=?, "
                "image_file_id=? WHERE id=?",
                (new_values[0], new_values[1], new_values[2], new_img, sid),
            )
        aw_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(audio_watch)")
        }
        if aw_cols and "alert_message_ids" not in aw_cols:
            conn.execute(
                "ALTER TABLE audio_watch ADD COLUMN alert_message_ids TEXT NOT NULL DEFAULT ''"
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
            cur = conn.execute(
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
                    notify_on_collab, collab_message_template, collab_edit_previous,
                    notify_on_drops, drops_game_id,
                    delete_other_alerts, pin_message,
                    top_donations, top_donations_template, is_demo,
                    notify_on_schedule_cancel, schedule_cancel_template,
                    use_stream_defaults, discord_webhook, webhook_url, webhook_secret,
                    stream_platform, stream_url, disable_notification, manual_template
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    int(delete_previous),
                    int(notify_delete_fail),
                    int(disable_link_preview),
                    int(bool(strip_name_mentions)),
                    int(bool(attach_chat_button)),
                    int(bool(attach_live_remind_button)),
                    custom_buttons if str(custom_buttons or "").strip() else "[]",
                    (
                        multistream_channels
                        if str(multistream_channels or "").strip()
                        else "[]"
                    ),
                    str(button_style or "").strip().lower()
                    if str(button_style or "").strip().lower()
                    in ("primary", "success", "danger")
                    else "",
                    max(0, int(delay_minutes)),
                    max(0, int(suppress_repeat_minutes)),
                    str(repeat_notify_minutes or ""),
                    int(bool(block_overlap)),
                    int(bool(block_repeat_when_last)),
                    max(0, int(schedule_reminder_minutes)),
                    int(bool(schedule_reminder_configured) or int(schedule_reminder_minutes) > 0),
                    int(bool(schedule_reminder_block_repeats)),
                    ignore_keywords,
                    int(bool(use_global_ignore)),
                    str(category_filter or ""),
                    image_file_id or None,
                    (image_position or "") if image_file_id else "",
                    int(enabled),
                    int(from_twitch_sync),
                    int(bool(from_watch_suggest)),
                    str(category_watch_prefs or ""),
                    str(release_watch_prefs or ""),
                    str(giveaway_watch_prefs or ""),
                    int(bool(notify_on_live)),
                    int(bool(notify_on_end)),
                    int(bool(notify_on_category_change)),
                    int(bool(notify_on_collab)),
                    str(collab_message_template or ""),
                    int(bool(collab_edit_previous) and bool(notify_on_collab)),
                    int(bool(notify_on_drops)),
                    str(drops_game_id or ""),
                    int(bool(delete_other_alerts)),
                    int(bool(pin_message)),
                    int(bool(top_donations)),
                    str(top_donations_template or ""),
                    int(bool(is_demo)),
                    int(bool(notify_on_schedule_cancel)),
                    str(schedule_cancel_template or ""),
                    int(bool(use_stream_defaults)),
                    webhook_store,
                    outbound_url_store,
                    outbound_secret_store,
                    plat,
                    str(stream_url or "").strip(),
                    int(
                        bool(disable_notification)
                        and dest_type not in ("discord", "webhook", "max", "vk")
                    ),
                    int(bool(manual_template)),
                ),
            )
            sub_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE subscriptions SET end_stream_stats = ? WHERE id = ?",
                (int(bool(end_stream_stats)), sub_id),
            )
        self.clear_welcome_demo_due_at(owner_id)
        return sub_id

    def get_subscription_by_id(self, sub_id: int) -> Subscription | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ?",
                (sub_id,),
            ).fetchone()
        return _row_to_sub(row) if row else None

    def list_subscriptions_with_chat_button(self) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(attach_chat_button, 0) != 0
                ORDER BY id
                """
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def disable_all_chat_buttons(self) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE subscriptions
                SET attach_chat_button = 0
                WHERE COALESCE(attach_chat_button, 0) != 0
                """
            )
            return int(cur.rowcount or 0)

    def set_last_message_id(
        self,
        sub_id: int,
        message_id: int | None,
        *,
        companion_message_id: int | None = None,
    ) -> None:
        with self._conn() as conn:
            if message_id is None:
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET last_message_id = NULL,
                        last_companion_message_id = NULL,
                        last_message_at = NULL
                    WHERE id = ?
                    """,
                    (sub_id,),
                )
            else:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET last_message_id = ?,
                        last_companion_message_id = ?,
                        last_message_at = ?
                    WHERE id = ?
                    """,
                    (message_id, companion_message_id, now_iso, sub_id),
                )

    def set_pinned_message_id(self, sub_id: int, message_id: int | None) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE subscriptions
                SET pinned_message_id = ?
                WHERE id = ?
                """,
                (message_id, sub_id),
            )

    def get_subs_due_previous_message_purge(
        self, older_than: datetime
    ) -> list[Subscription]:
        cutoff = older_than.astimezone(timezone.utc).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(delete_previous, 0) != 0
                  AND last_message_id IS NOT NULL
                  AND dest_type NOT IN ('dm', 'discord', 'webhook', 'max', 'vk')
                  AND (
                    last_message_at IS NULL
                    OR last_message_at <= ?
                  )
                ORDER BY id
                """,
                (cutoff,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def set_notify_cooldown(self, sub_id: int, minutes: int) -> None:
        if minutes <= 0:
            return
        until = datetime.now(timezone.utc).timestamp() + minutes * 60
        until_iso = datetime.fromtimestamp(until, tz=timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                "UPDATE subscriptions SET notify_cooldown_until = ? WHERE id = ?",
                (until_iso, sub_id),
            )

    def clear_notify_cooldown(self, sub_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE subscriptions SET notify_cooldown_until = NULL WHERE id = ?",
                (sub_id,),
            )

    def set_last_schedule_reminder_segment(
        self, sub_id: int, segment_id: str, *, day: str | None = None
    ) -> None:
        with self._conn() as conn:
            if day is None:
                conn.execute(
                    "UPDATE subscriptions SET last_schedule_reminder_segment_id = ? WHERE id = ?",
                    (segment_id, sub_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET last_schedule_reminder_segment_id = ?,
                        last_schedule_reminder_day = ?
                    WHERE id = ?
                    """,
                    (segment_id, str(day or "").strip() or None, sub_id),
                )

    def get_subscriptions_by_owner(self, owner_id: int) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM subscriptions WHERE owner_id = ? ORDER BY id",
                (owner_id,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_subscription(self, sub_id: int, owner_id: int) -> Subscription | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ? AND owner_id = ?",
                (sub_id, owner_id),
            ).fetchone()
        return _row_to_sub(row) if row else None

    def toggle_subscription(self, sub_id: int, owner_id: int) -> bool | None:
        sub = self.get_subscription(sub_id, owner_id)
        if not sub:
            return None
        new_state = 0 if sub.enabled else 1
        with self._conn() as conn:
            if new_state:
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET enabled = 1, delivery_paused = 0
                    WHERE id = ? AND owner_id = ?
                    """,
                    (sub_id, owner_id),
                )
            else:
                conn.execute(
                    "UPDATE subscriptions SET enabled = 0 WHERE id = ? AND owner_id = ?",
                    (sub_id, owner_id),
                )
        return bool(new_state)

    def enable_all_subscriptions(
        self, owner_id: int, *, demo: bool = False, max_count: int | None = None
    ) -> int:
        sub = """
            SELECT id FROM subscriptions
            WHERE owner_id = ? AND enabled = 0 AND is_demo = ? AND trial_paused = 0
              AND COALESCE(delivery_paused, 0) = 0
            ORDER BY id
        """
        params: list[object] = [owner_id, int(bool(demo))]
        if max_count is not None:
            sub += " LIMIT ?"
            params.append(max(0, int(max_count)))
        with self._conn() as conn:
            cur = conn.execute(
                f"UPDATE subscriptions SET enabled = 1 WHERE id IN ({sub})",
                params,
            )
            return int(cur.rowcount)


    def delete_subscription(self, sub_id: int, owner_id: int, *, to_cart: bool = True) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ? AND owner_id = ?",
                (sub_id, owner_id),
            ).fetchone()
            if not row:
                return False
            sub = _row_to_sub(row)
            if to_cart:
                payload = _subscription_cart_snapshot(sub)
                deleted_at = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT INTO deleted_subscriptions_cart (
                        owner_id, is_demo, deleted_at, subscription_json
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        owner_id,
                        int(bool(sub.is_demo)),
                        deleted_at,
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )
            cur = conn.execute(
                "DELETE FROM subscriptions WHERE id = ? AND owner_id = ?",
                (sub_id, owner_id),
            )
        return cur.rowcount > 0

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
        cutoff_iso = cutoff.astimezone(timezone.utc).isoformat()
        with self._conn() as conn:
            # Always cap physical storage to avoid an unbounded cart.
            # UI may request 10/30 days, but we never keep >30 days overall.
            max_cutoff = datetime.now(timezone.utc) - timedelta(days=30)
            effective_cutoff = max(cutoff, max_cutoff)
            effective_cutoff_iso = effective_cutoff.astimezone(timezone.utc).isoformat()
            rows = conn.execute(
                """
                SELECT id, deleted_at, subscription_json
                FROM deleted_subscriptions_cart
                WHERE owner_id = ?
                  AND is_demo = ?
                  AND deleted_at >= ?
                ORDER BY deleted_at DESC
                LIMIT ?
                """,
                (owner_id, int(bool(is_demo)), effective_cutoff_iso, limit),
            ).fetchall()
        return [
            _cart_item_from_row(int(r["id"]), r["deleted_at"], r["subscription_json"])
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
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        cutoff_iso = cutoff.astimezone(timezone.utc).isoformat()
        cart_ids = [int(i) for i in cart_ids if str(i)]
        if not cart_ids:
            return 0, 0

        placeholders = ",".join("?" for _ in cart_ids)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, subscription_json
                FROM deleted_subscriptions_cart
                WHERE owner_id = ?
                  AND is_demo = ?
                  AND id IN ({placeholders})
                  AND deleted_at >= ?
                """,
                (owner_id, int(bool(is_demo)), *cart_ids, cutoff_iso),
            ).fetchall()
            restored = enabled_restored = 0
            slots_used = 0
            for r in rows:
                try:
                    payload = json.loads(r["subscription_json"] or "{}")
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
                        release_watch_prefs=str(
                            payload.get("release_watch_prefs") or ""
                        ),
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
                restore_dest = str(payload.get("dest_type") or "dm")
                restore_webhook = str(payload.get("discord_webhook") or "")
                restore_wh_url = str(payload.get("webhook_url") or "")
                restore_wh_secret = str(payload.get("webhook_secret") or "")
                restore_chat = int(payload.get("chat_id") or owner_id)
                restore_thread = payload.get("thread_id")
                restore_pin = int(bool(payload.get("pin_message")))
                restore_delete = int(bool(payload.get("delete_previous")))
                if restore_dest == "discord":
                    restore_chat = 0
                    restore_thread = None
                    restore_pin = 0
                    restore_wh_url = ""
                    restore_wh_secret = ""
                    from token_crypto import ensure_encrypted

                    # Snapshot may be plaintext or enc:v1:; normalize to enc:v2:.
                    restore_webhook = ensure_encrypted(restore_webhook)
                elif restore_dest == "webhook":
                    restore_chat = 0
                    restore_thread = None
                    restore_pin = 0
                    restore_delete = 0
                    restore_webhook = ""
                    from token_crypto import ensure_encrypted

                    restore_wh_url = ensure_encrypted(restore_wh_url)
                    restore_wh_secret = ensure_encrypted(restore_wh_secret)
                elif restore_dest == "vk":
                    restore_thread = None
                    restore_pin = 0
                    restore_delete = 0
                    restore_webhook = ""
                    restore_wh_url = ""
                    from token_crypto import ensure_encrypted

                    restore_wh_secret = (
                        ensure_encrypted(restore_wh_secret)
                        if restore_wh_secret
                        else ""
                    )
                else:
                    restore_webhook = ""
                    restore_wh_url = ""
                    restore_wh_secret = ""
                conn.execute(
                    """
                    INSERT INTO subscriptions (
owner_id, twitch_username, twitch_user_id,
                        message_template, dest_type, chat_id, thread_id,
                        delete_previous, notify_delete_fail, disable_link_preview,
                        strip_name_mentions, attach_chat_button, attach_live_remind_button,
                        custom_buttons, multistream_channels, button_style,
                        delay_minutes, suppress_repeat_minutes,
                        repeat_notify_minutes, block_overlap, block_repeat_when_last,
                        schedule_reminder_minutes, schedule_reminder_configured,
                        schedule_reminder_block_repeats,
                        ignore_keywords, use_global_ignore,
                        category_filter,
                        image_file_id, image_position, enabled,
                        from_twitch_sync, from_watch_suggest,
                        category_watch_prefs, release_watch_prefs, giveaway_watch_prefs,
                        notify_on_live, notify_on_end, notify_on_category_change,
                        notify_on_collab, collab_message_template, collab_edit_previous,
                        notify_on_drops, drops_game_id,
                        delete_other_alerts, pin_message,
                        top_donations, top_donations_template, is_demo,
                        notify_on_schedule_cancel, schedule_cancel_template,
                        use_stream_defaults, discord_webhook, webhook_url, webhook_secret,
                        disable_notification, manual_template
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owner_id,
                        payload.get("twitch_username") or "",
                        payload.get("twitch_user_id") or "",
                        payload.get("message_template") or "",
                        restore_dest,
                        restore_chat,
                        restore_thread,
                        restore_delete,
                        int(bool(payload.get("notify_delete_fail"))) if restore_delete else 0,
                        int(bool(payload.get("disable_link_preview"))),
                        int(bool(payload.get("strip_name_mentions"))),
                        int(bool(payload.get("attach_chat_button"))),
                        int(bool(payload.get("attach_live_remind_button"))),
                        payload.get("custom_buttons") or "[]",
                        payload.get("multistream_channels") or "[]",
                        (
                            str(payload.get("button_style") or "").strip().lower()
                            if str(payload.get("button_style") or "").strip().lower()
                            in ("primary", "success", "danger")
                            else ""
                        ),
                        int(payload.get("delay_minutes") or 0),
                        int(payload.get("suppress_repeat_minutes") or 0),
                        str(payload.get("repeat_notify_minutes") or ""),
                        int(bool(payload.get("block_overlap"))),
                        int(bool(payload.get("block_repeat_when_last"))),
                        int(payload.get("schedule_reminder_minutes") or 0),
                        int(bool(payload.get("schedule_reminder_configured"))),
                        int(bool(payload.get("schedule_reminder_block_repeats"))),
                        payload.get("ignore_keywords") or "",
                        int(bool(payload.get("use_global_ignore"))),
                        payload.get("category_filter") or "",
                        payload.get("image_file_id"),
                        payload.get("image_position") or "",
                        int(bool(payload.get("enabled"))),
                        int(bool(payload.get("from_twitch_sync"))),
                        int(bool(payload.get("from_watch_suggest"))),
                        payload.get("category_watch_prefs") or "",
                        payload.get("release_watch_prefs") or "",
                        payload.get("giveaway_watch_prefs") or "",
                        int(bool(payload.get("notify_on_live"))),
                        int(bool(payload.get("notify_on_end"))),
                        int(bool(payload.get("notify_on_category_change"))),
                        int(bool(payload.get("notify_on_collab"))),
                        str(payload.get("collab_message_template") or ""),
                        int(
                            bool(payload.get("collab_edit_previous"))
                            and bool(payload.get("notify_on_collab"))
                        ),
                        int(bool(payload.get("notify_on_drops"))),
                        payload.get("drops_game_id") or "",
                        int(bool(payload.get("delete_other_alerts"))),
                        restore_pin,
                        int(bool(payload.get("top_donations"))),
                        payload.get("top_donations_template") or "",
                        int(bool(payload.get("is_demo"))),
                        int(bool(payload.get("notify_on_schedule_cancel"))),
                        str(payload.get("schedule_cancel_template") or ""),
                        int(bool(payload.get("use_stream_defaults"))),
                        restore_webhook,
                        restore_wh_url,
                        restore_wh_secret,
                        int(bool(payload.get("disable_notification")))
                        if restore_dest in ("dm", "chat", "channel", "group")
                        else 0,
                        int(bool(payload.get("manual_template"))),
                    ),
                )
                sub_id = int(
                    conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                )
                conn.execute(
                    "UPDATE subscriptions SET end_stream_stats = ? WHERE id = ?",
                    (int(bool(payload.get("end_stream_stats"))), sub_id),
                )
                # Materialize `subscriptions` row through existing invariants:
                # restore snapshots only (not sync caches).
                conn.execute("DELETE FROM deleted_subscriptions_cart WHERE id = ? AND owner_id = ?",
                    (int(r["id"]), owner_id),
                )
                restored += 1
            return restored, enabled_restored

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
        placeholders = ",".join("?" for _ in cart_ids)
        with self._conn() as conn:
            cur = conn.execute(
                f"""
                DELETE FROM deleted_subscriptions_cart
                WHERE owner_id = ?
                  AND is_demo = ?
                  AND id IN ({placeholders})
                """,
                (owner_id, int(bool(is_demo)), *cart_ids),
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
            "faceit_player_id",
            "faceit_game",
            "faceit_nickname",
            "notify_faceit_match_ready",
            "notify_faceit_match_finished",
            "faceit_match_seen",
            "delete_other_alerts",
            "pin_message",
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
        }
        updates: list[str] = []
        values: list[object] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key} = ?")
            if key in (
                "delete_previous",
                "notify_delete_fail",
                "disable_link_preview",
                "disable_notification",
                "manual_template",
                "end_stream_stats",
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
                "notify_faceit_match_ready",
                "notify_faceit_match_finished",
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
                values.append(int(bool(value)))
            elif key in (
                "delay_minutes",
                "suppress_repeat_minutes",
                "schedule_reminder_minutes",
            ):
                values.append(max(0, int(value)))
            elif key in ("discord_webhook", "webhook_url", "webhook_secret"):
                from token_crypto import ensure_encrypted

                values.append(ensure_encrypted(str(value or "").strip()))
            elif key in (
                "ignore_keywords",
                "repeat_notify_minutes",
                "category_filter",
                "drops_game_id",
                "faceit_player_id",
                "faceit_game",
                "faceit_nickname",
                "faceit_match_seen",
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
                "last_schedule_reminder_day",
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
            cur = conn.execute(
                f"UPDATE subscriptions SET {', '.join(updates)} "
                "WHERE id = ? AND owner_id = ?",
                values,
            )
            updated = cur.rowcount > 0
            if updated and mark_sync_edited:
                conn.execute(
                    """
                    UPDATE subscriptions SET sync_user_edited = 1
                    WHERE id = ? AND owner_id = ? AND from_twitch_sync = 1
                    """,
                    (sub_id, owner_id),
                )
        return updated

    def get_user_locale(self, user_id: int) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT locale FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        if not row or not row["locale"]:
            return None
        return str(row["locale"])

    def get_user_locales(self, user_ids: list[int]) -> dict[int, str | None]:
        if not user_ids:
            return {}
        unique = list(dict.fromkeys(int(uid) for uid in user_ids))
        out: dict[int, str | None] = {uid: None for uid in unique}
        placeholders = ",".join("?" for _ in unique)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT user_id, locale FROM users WHERE user_id IN ({placeholders})",
                unique,
            ).fetchall()
        for row in rows:
            loc = row["locale"]
            out[int(row["user_id"])] = str(loc) if loc else None
        return out

    def set_user_locale(self, user_id: int, locale: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE users SET locale = ? WHERE user_id = ?",
                (locale, user_id),
            )

    def get_user_start_arg(self, user_id: int) -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT start_arg FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        if not row or not row["start_arg"]:
            return ""
        return str(row["start_arg"])

    def set_user_start_arg(self, user_id: int, start_arg: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE users SET start_arg = ? WHERE user_id = ?",
                (start_arg, user_id),
            )

    def get_unique_twitch_user_ids(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT twitch_user_id
                FROM subscriptions
                WHERE enabled = 1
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
                  AND COALESCE(notify_on_drops, 0) = 0
                  AND COALESCE(notify_faceit_match_ready, 0) = 0
                  AND COALESCE(notify_faceit_match_finished, 0) = 0
                  AND (
                    notify_on_live = 1
                    OR notify_on_end = 1
                    OR notify_on_category_change = 1
                )
                """
            ).fetchall()
        return [r["twitch_user_id"] for r in rows]

    def get_enabled_external_live_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = 1
                  AND notify_on_live = 1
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
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_enabled_team_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = 1
                  AND COALESCE(stream_platform, 'twitch') = 'twitch_team'
                  AND COALESCE(category_watch_prefs, '') = ''
                  AND COALESCE(release_watch_prefs, '') = ''
                  AND COALESCE(giveaway_watch_prefs, '') = ''
                  AND (
                    notify_on_live = 1
                    OR notify_on_end = 1
                    OR notify_on_category_change = 1
                  )
                ORDER BY id
                """
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_enabled_category_watch_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = 1
                  AND notify_on_live = 1
                  AND COALESCE(category_watch_prefs, '') != ''
                ORDER BY id
                """
            ).fetchall()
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
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = 1
                  AND notify_on_drops = 1
                  AND COALESCE(drops_game_id, '') != ''
                ORDER BY id
                """
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_enabled_faceit_match_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE enabled = 1
                  AND COALESCE(faceit_player_id, '') != ''
                  AND (
                    COALESCE(notify_faceit_match_ready, 0) = 1
                    OR COALESCE(notify_faceit_match_finished, 0) = 1
                  )
                ORDER BY id
                """
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def set_category_watch_live_state(
        self, sub_id: int, live_ids: list[str], *, primed: bool
    ) -> None:
        payload = json.dumps(list(live_ids), ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE subscriptions
                SET category_watch_live_ids = ?, category_watch_primed = ?
                WHERE id = ?
                """,
                (payload, int(bool(primed)), sub_id),
            )

    def get_unique_schedule_reminder_twitch_ids(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT twitch_user_id
                FROM subscriptions
                WHERE enabled = 1
                  AND (
                    schedule_reminder_minutes > 0
                    OR (
                      notify_on_schedule_cancel = 1
                      AND TRIM(COALESCE(schedule_cancel_template, '')) != ''
                    )
                  )
                """
            ).fetchall()
        return [r["twitch_user_id"] for r in rows]

    def get_enabled_by_twitch_user_id(self, twitch_user_id: str) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE twitch_user_id = ? AND enabled = 1
                ORDER BY id
                """,
                (twitch_user_id,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_subs_with_pinned_message(
        self, twitch_user_id: str | None = None
    ) -> list[Subscription]:
        with self._conn() as conn:
            if twitch_user_id is None:
                rows = conn.execute(
                    """
                    SELECT * FROM subscriptions
                    WHERE pinned_message_id IS NOT NULL
                    ORDER BY id
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM subscriptions
                    WHERE twitch_user_id = ?
                      AND pinned_message_id IS NOT NULL
                    ORDER BY id
                    """,
                    (twitch_user_id,),
                ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_all_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT owner_id FROM subscriptions ORDER BY owner_id"
            ).fetchall()
        return [int(r["owner_id"]) for r in rows]

    def get_owners_with_enabled_subscriptions(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT owner_id FROM subscriptions
                WHERE enabled = 1 AND COALESCE(is_demo, 0) = 0
                ORDER BY owner_id
                """
            ).fetchall()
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
            conn.execute(
                """
                INSERT INTO users (
                    user_id, bot_blocked, bot_blocked_at, last_interaction_at,
                    topics_enabled, topics_intro_sent
                )
                VALUES (?, 0, NULL, ?, 1, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    bot_blocked = 0,
                    bot_blocked_at = NULL,
                    last_interaction_at = excluded.last_interaction_at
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
            conn.execute(
                "DELETE FROM user_usernames WHERE user_id = ? AND username <> ?",
                (int(user_id), handle),
            )
            conn.execute(
                """
                INSERT INTO user_usernames (username, user_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    user_id = excluded.user_id,
                    updated_at = excluded.updated_at
                """,
                (handle, int(user_id), now),
            )

    def get_user_id_by_username(self, username: str) -> int | None:
        handle = str(username or "").strip().lstrip("@").lower()
        if not handle:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT user_id FROM user_usernames WHERE username = ?", (handle,)
            ).fetchone()
        return int(row["user_id"]) if row else None

    def add_chat_publisher(
        self, chat_id: int, user_id: int, granted_by: int
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO chat_publishers (chat_id, user_id, granted_by)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    granted_by = excluded.granted_by
                """,
                (int(chat_id), int(user_id), int(granted_by)),
            )

    def remove_chat_publisher(self, chat_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM chat_publishers WHERE chat_id = ? AND user_id = ?",
                (int(chat_id), int(user_id)),
            )
            return cur.rowcount > 0

    def list_chat_publishers(self, chat_id: int) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM chat_publishers
                WHERE chat_id = ?
                ORDER BY created_at, user_id
                """,
                (int(chat_id),),
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def is_chat_publisher(self, chat_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM chat_publishers
                WHERE chat_id = ? AND user_id = ?
                """,
                (int(chat_id), int(user_id)),
            ).fetchone()
        return row is not None

    def list_chat_ids_granted_by(self, granted_by: int) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT chat_id FROM chat_publishers
                WHERE granted_by = ?
                ORDER BY chat_id
                """,
                (int(granted_by),),
            ).fetchall()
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
            conn.execute(
                """
                INSERT INTO user_display_names (
                    user_id, first_name, last_name, full_name, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    first_name = excluded.first_name,
                    last_name = excluded.last_name,
                    full_name = excluded.full_name,
                    updated_at = excluded.updated_at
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
            rows = conn.execute(
                """
                SELECT d.user_id, d.first_name, d.last_name, d.full_name, u.username
                FROM user_display_names d
                LEFT JOIN user_usernames u ON u.user_id = d.user_id
                WHERE d.full_name = ?
                   OR d.full_name LIKE ? || ' %'
                   OR d.full_name LIKE '% ' || ?
                   OR d.full_name LIKE '% ' || ? || ' %'
                ORDER BY
                    CASE
                        WHEN d.full_name = ? THEN 0
                        WHEN d.full_name LIKE ? || ' %' THEN 1
                        WHEN d.full_name LIKE '% ' || ? THEN 2
                        ELSE 3
                    END,
                    d.updated_at DESC
                LIMIT ?
                """,
                (q, q, q, q, q, q, q, cap),
            ).fetchall()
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
            conn.execute(
                """
                UPDATE users
                SET last_interaction_at = ?
                WHERE user_id = ?
                  AND (
                    last_interaction_at IS NULL
                    OR last_interaction_at < ?
                  )
                """,
                (now, user_id, now - 86400),
            )

    def get_user_first_seen(self, user_id: int) -> datetime | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT first_seen FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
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
            row = conn.execute(
                "SELECT 1 FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return row is not None

    def ping(self) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT 1").fetchone()
        return row is not None

    def count_users(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"]) if row else 0

    def list_lucky_monthly_candidate_ids(self) -> list[int]:
        """Non-blocked users without lifetime or active Stars (features filtered in app)."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(bot_blocked, 0) = 0
                  AND COALESCE(premium_permanent, 0) = 0
                  AND COALESCE(premium_stars_until, 0)
                      <= CAST(strftime('%s', 'now') AS INTEGER)
                ORDER BY user_id
                """
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def count_new_users_since(self, since: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        since_s = since_utc.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE first_seen >= ?",
                (since_s,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_new_users_between(self, since: datetime, until: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        until_utc = until.astimezone(timezone.utc) if until.tzinfo else until.replace(tzinfo=timezone.utc)
        since_s = since_utc.strftime("%Y-%m-%d %H:%M:%S")
        until_s = until_utc.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE first_seen >= ? AND first_seen < ?",
                (since_s, until_s),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_stars_payers_since(self, since: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        since_s = since_utc.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM users
                WHERE premium_stars_paid_at IS NOT NULL
                  AND premium_stars_paid_at >= ?
                """,
                (since_s,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_stars_payers_between(self, since: datetime, until: datetime) -> int:
        since_utc = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)
        until_utc = until.astimezone(timezone.utc) if until.tzinfo else until.replace(tzinfo=timezone.utc)
        since_s = since_utc.strftime("%Y-%m-%d %H:%M:%S")
        until_s = until_utc.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM users
                WHERE premium_stars_paid_at IS NOT NULL
                  AND premium_stars_paid_at >= ?
                  AND premium_stars_paid_at < ?
                """,
                (since_s, until_s),
            ).fetchone()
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
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO premium_purchases (
                    user_id, charge_id, kind, stars, features, until_unix,
                    source, source_feature, is_renewal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    int(bool(is_renewal)),
                ),
            )
            return int(cur.rowcount) > 0

    def _premium_purchase_from_row(self, r) -> PremiumPurchase:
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
            paid_at=str(r["paid_at"] or ""),
            is_renewal=bool(r["is_renewal"]) if "is_renewal" in keys else False,
            user_refund=bool(r["user_refund"]) if "user_refund" in keys else False,
        )

    def get_premium_purchase_by_charge(self, charge_id: str) -> PremiumPurchase | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            r = conn.execute(
                """
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal, user_refund
                FROM premium_purchases
                WHERE charge_id = ?
                """,
                (cid,),
            ).fetchone()
        if not r:
            return None
        return self._premium_purchase_from_row(r)

    def get_premium_purchase_by_id(self, purchase_id: int) -> PremiumPurchase | None:
        pid = int(purchase_id or 0)
        if pid <= 0:
            return None
        with self._conn() as conn:
            r = conn.execute(
                """
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal, user_refund
                FROM premium_purchases
                WHERE id = ?
                """,
                (pid,),
            ).fetchone()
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
        clauses = ["user_id = ?"]
        params: list[object] = [uid]
        if exclude_user_refund:
            clauses.append("COALESCE(user_refund, 0) = 0")
        if paid_after_unix is not None and int(paid_after_unix) > 0:
            clauses.append("paid_at >= datetime(?, 'unixepoch')")
            params.append(int(paid_after_unix))
        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal, user_refund
                FROM premium_purchases
                WHERE {where}
                ORDER BY paid_at DESC, id DESC
                """,
                params,
            ).fetchall()
        return [self._premium_purchase_from_row(r) for r in rows]

    def set_premium_purchase_user_refund(
        self, charge_id: str, *, user_refund: bool = True
    ) -> bool:
        cid = str(charge_id or "").strip()
        if not cid:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE premium_purchases
                SET user_refund = ?
                WHERE charge_id = ?
                """,
                (1 if user_refund else 0, cid),
            )
            return int(cur.rowcount or 0) > 0

    def get_premium_refund_surcharge(self, user_id: int) -> dict[str, int]:
        import json

        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(premium_refund_surcharge, '') AS premium_refund_surcharge
                FROM users WHERE user_id = ?
                """,
                (int(user_id),),
            ).fetchone()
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
            conn.execute(
                """
                UPDATE users SET
                    premium_refund_surcharge = ?
                WHERE user_id = ?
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
            conn.execute(
                """
                UPDATE users SET
                    premium_attr_source = ?,
                    premium_attr_feature = ?,
                    premium_attr_at = ?
                WHERE user_id = ?
                """,
                (src, str(feature or "").strip(), int(time.time()), int(user_id)),
            )

    def get_premium_pay_attribution(self, user_id: int) -> dict[str, str] | None:
        import time

        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(premium_attr_source, '') AS premium_attr_source,
                       COALESCE(premium_attr_feature, '') AS premium_attr_feature,
                       COALESCE(premium_attr_at, 0) AS premium_attr_at
                FROM users WHERE user_id = ?
                """,
                (int(user_id),),
            ).fetchone()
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
            conn.execute(
                """
                UPDATE users
                SET premium_attr_source = '',
                    premium_attr_feature = '',
                    premium_attr_at = 0
                WHERE user_id = ?
                """,
                (int(user_id),),
            )

    def list_undigested_premium_purchases(self) -> list[PremiumPurchase]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, charge_id, kind, stars, features, until_unix,
                       source, source_feature, paid_at, is_renewal
                FROM premium_purchases
                WHERE digest_sent_at IS NULL
                ORDER BY paid_at, id
                """
            ).fetchall()
        return [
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
                paid_at=str(r["paid_at"] or ""),
                is_renewal=bool(r["is_renewal"]) if "is_renewal" in r.keys() else False,
            )
            for r in rows
        ]

    def mark_premium_purchases_digested(self, purchase_ids: list[int]) -> int:
        ids = [int(i) for i in purchase_ids if int(i) > 0]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._conn() as conn:
            cur = conn.execute(
                f"""
                UPDATE premium_purchases
                SET digest_sent_at = datetime('now')
                WHERE digest_sent_at IS NULL AND id IN ({placeholders})
                """,
                ids,
            )
            return int(cur.rowcount)

    def list_active_trial_users(self, *, now_unix: int | None = None) -> list[tuple[int, int]]:
        now = int(now_unix if now_unix is not None else datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id, COALESCE(premium_trial_until, 0) AS premium_trial_until
                FROM users
                WHERE COALESCE(premium_trial_until, 0) > ?
                ORDER BY premium_trial_until, user_id
                """,
                (now,),
            ).fetchall()
        return [(int(r["user_id"]), int(r["premium_trial_until"])) for r in rows]

    def list_expired_trial_users(self, *, now_unix: int | None = None) -> list[tuple[int, int]]:
        now = int(now_unix if now_unix is not None else datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id, COALESCE(premium_trial_until, 0) AS premium_trial_until
                FROM users
                WHERE COALESCE(premium_trial_until, 0) > 0
                  AND COALESCE(premium_trial_until, 0) <= ?
                ORDER BY premium_trial_until, user_id
                """,
                (now,),
            ).fetchall()
        return [(int(r["user_id"]), int(r["premium_trial_until"])) for r in rows]

    def set_referred_by(self, user_id: int, referrer_id: int) -> bool:
        if user_id == referrer_id or referrer_id <= 0:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET referred_by = ?
                WHERE user_id = ?
                  AND (referred_by IS NULL OR referred_by = 0)
                """,
                (referrer_id, user_id),
            )
            return cur.rowcount > 0

    def get_referred_by(self, user_id: int) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT referred_by FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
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
            try:
                conn.execute(
                    """
                    INSERT INTO referral_credits (
                        referrer_id, invitee_id, charge_id, stars_paid, commission_stars
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        referrer_id,
                        invitee_id,
                        charge_id,
                        int(stars_paid),
                        int(commission_stars),
                    ),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def get_referral_stats(self, user_id: int) -> ReferralStats:
        with self._conn() as conn:
            invited = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE referred_by = ?",
                (user_id,),
            ).fetchone()["n"]
            payments = conn.execute(
                "SELECT COUNT(*) AS n FROM referral_credits WHERE referrer_id = ?",
                (user_id,),
            ).fetchone()["n"]
            earned = conn.execute(
                """
                SELECT COALESCE(SUM(commission_stars), 0) AS n
                FROM referral_credits WHERE referrer_id = ?
                """,
                (user_id,),
            ).fetchone()["n"]
            withdrawn = conn.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS n
                FROM referral_withdrawals
                WHERE user_id = ? AND status IN ('pending', 'paid')
                """,
                (user_id,),
            ).fetchone()["n"]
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
            earned = conn.execute(
                """
                SELECT COALESCE(SUM(commission_stars), 0) AS n
                FROM referral_credits WHERE referrer_id = ?
                """,
                (user_id,),
            ).fetchone()["n"]
            withdrawn = conn.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS n
                FROM referral_withdrawals
                WHERE user_id = ? AND status IN ('pending', 'paid')
                """,
                (user_id,),
            ).fetchone()["n"]
            available = int(earned) - int(withdrawn)
            if amount > available:
                return None
            cur = conn.execute(
                """
                INSERT INTO referral_withdrawals (user_id, amount, status)
                VALUES (?, ?, 'pending')
                """,
                (user_id, amount),
            )
            return int(cur.lastrowid)

    def get_referral_withdrawal(self, withdrawal_id: int) -> ReferralWithdrawal | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals WHERE id = ?
                """,
                (withdrawal_id,),
            ).fetchone()
        return _row_to_referral_withdrawal(row) if row else None

    def list_referral_withdrawals(
        self, user_id: int, *, limit: int = 20
    ) -> list[ReferralWithdrawal]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, int(limit)),
            ).fetchall()
        return [_row_to_referral_withdrawal(r) for r in rows]

    def list_pending_referral_withdrawals(self) -> list[ReferralWithdrawal]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals
                WHERE status = 'pending'
                ORDER BY id ASC
                """
            ).fetchall()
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

        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=ALERT_HISTORY_PREMIUM_DAYS)
        ).strftime("%Y-%m-%d %H:%M:%S")
        body = (message_text or "").strip()
        if len(body) > 4096:
            body = body[:4096]
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO alert_history (
                    owner_id, subscription_id, twitch_username, alert_type, message_text,
                    twitch_user_id, stream_id, vod_id, vod_offset_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            conn.execute(
                """
                DELETE FROM alert_history
                WHERE owner_id = ? AND sent_at < ?
                """,
                (owner_id, cutoff),
            )

    def set_alert_history_vod_id(self, history_id: int, vod_id: str) -> None:
        vid = (vod_id or "").strip()
        if not vid:
            return
        with self._conn() as conn:
            conn.execute(
                "UPDATE alert_history SET vod_id = ? WHERE id = ?",
                (vid, int(history_id)),
            )

    def set_alert_history_viewed(
        self, owner_id: int, history_id: int, *, viewed: bool
    ) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE alert_history
                SET viewed = ?
                WHERE id = ? AND owner_id = ?
                """,
                (1 if viewed else 0, int(history_id), int(owner_id)),
            )
            return cur.rowcount > 0

    def set_alert_history_viewed_below(
        self, owner_id: int, history_id: int, *, viewed: bool = True
    ) -> int:
        # History UI is newest-first (id DESC); "below" = this row and older (id <=).
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE alert_history
                SET viewed = ?
                WHERE owner_id = ? AND id <= ?
                """,
                (1 if viewed else 0, int(owner_id), int(history_id)),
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
            if since is not None:
                if since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)
                since_s = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                rows = conn.execute(
                    """
                    SELECT id, owner_id, subscription_id, twitch_username,
                           alert_type, message_text, sent_at,
                           twitch_user_id, stream_id, vod_id, vod_offset_seconds,
                           viewed
                    FROM alert_history
                    WHERE owner_id = ? AND sent_at >= ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (owner_id, since_s, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, owner_id, subscription_id, twitch_username,
                           alert_type, message_text, sent_at,
                           twitch_user_id, stream_id, vod_id, vod_offset_seconds,
                           viewed
                    FROM alert_history
                    WHERE owner_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (owner_id, int(limit)),
                ).fetchall()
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
            conn.execute(
                """
                INSERT INTO ai_subscription_log (
                    user_id, prompt_text, outcome, reject_reason,
                    alert_type, twitch_login, dest, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
            conn.execute(
                """
                INSERT INTO alert_delivery_log (
                    owner_id, subscription_id, dest_type, chat_id, message_id,
                    thread_id, twitch_username, alert_type, twitch_user_id, stream_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            clauses.append("owner_id = ?")
            params.append(int(owner_id))
        if since is not None:
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            clauses.append("sent_at >= ?")
            params.append(since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, owner_id, subscription_id, dest_type, chat_id, message_id,
                       thread_id, twitch_username, alert_type, twitch_user_id,
                       stream_id, sent_at
                FROM alert_delivery_log
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [_row_to_alert_delivery_log(r) for r in rows]

    def list_alert_delivery_log_for_subscription(
        self, subscription_id: int
    ) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, owner_id, subscription_id, dest_type, chat_id, message_id,
                       thread_id, twitch_username, alert_type, twitch_user_id,
                       stream_id, sent_at
                FROM alert_delivery_log
                WHERE subscription_id = ?
                ORDER BY id
                """,
                (int(subscription_id),),
            ).fetchall()
        return [_row_to_alert_delivery_log(r) for r in rows]

    def resolve_referral_withdrawal(
        self, withdrawal_id: int, status: str
    ) -> ReferralWithdrawal | None:
        if status not in ("paid", "rejected"):
            return None
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE referral_withdrawals
                SET status = ?, resolved_at = datetime('now')
                WHERE id = ? AND status = 'pending'
                """,
                (status, withdrawal_id),
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute(
                """
                SELECT id, user_id, amount, status, created_at, resolved_at
                FROM referral_withdrawals WHERE id = ?
                """,
                (withdrawal_id,),
            ).fetchone()
        return _row_to_referral_withdrawal(row) if row else None

    def set_bot_blocked(self, user_id: int, blocked: bool) -> None:
        now = int(datetime.now(timezone.utc).timestamp())
        with self._conn() as conn:
            if blocked:
                conn.execute(
                    """
                    UPDATE users SET
                        bot_blocked = 1,
                        bot_blocked_at = CASE
                            WHEN COALESCE(bot_blocked, 0) = 1
                             AND bot_blocked_at IS NOT NULL
                            THEN bot_blocked_at
                            ELSE ?
                        END
                    WHERE user_id = ?
                    """,
                    (now, user_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE users SET
                        bot_blocked = 0,
                        bot_blocked_at = NULL
                    WHERE user_id = ?
                    """,
                    (user_id,),
                )

    def is_bot_blocked(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT bot_blocked FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return False
        return bool(row["bot_blocked"])

    def get_bot_blocked_at(self, user_id: int) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT bot_blocked_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row or row["bot_blocked_at"] is None:
            return None
        return int(row["bot_blocked_at"])

    def set_bot_blocked_at(self, user_id: int, blocked_at_unix: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET bot_blocked_at = ?
                WHERE user_id = ? AND COALESCE(bot_blocked, 0) = 1
                """,
                (int(blocked_at_unix), user_id),
            )

    def set_welcome_demo_due_at(self, user_id: int, due_at_unix: int | None) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE users SET welcome_demo_due_at = ? WHERE user_id = ?",
                (None if due_at_unix is None else int(due_at_unix), user_id),
            )

    def get_welcome_demo_due_at(self, user_id: int) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT welcome_demo_due_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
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
            rows = conn.execute(
                """
                SELECT u.user_id
                FROM users u
                WHERE u.welcome_demo_due_at IS NOT NULL
                  AND u.welcome_demo_due_at <= ?
                  AND COALESCE(u.bot_blocked, 0) = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM subscriptions s WHERE s.owner_id = u.user_id
                  )
                ORDER BY u.welcome_demo_due_at ASC
                LIMIT ?
                """,
                (now, lim),
            ).fetchall()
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
            cur = conn.execute(
                """
                UPDATE users
                SET engagement_nudge_day = ?
                WHERE user_id = ?
                  AND (
                      engagement_nudge_day IS NULL
                      OR engagement_nudge_day <> ?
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
            cur = conn.execute(
                """
                UPDATE users
                SET wizard_draft_remind_due_at = ?
                WHERE user_id = ?
                  AND COALESCE(wizard_draft_reminded, 0) = 0
                  AND wizard_draft_remind_due_at IS NULL
                """,
                (int(due_at_unix), int(user_id)),
            )
            return cur.rowcount > 0

    def get_wizard_draft_remind_due_at(self, user_id: int) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT wizard_draft_remind_due_at FROM users WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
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
            rows = conn.execute(
                """
                SELECT user_id
                FROM users
                WHERE wizard_draft_remind_due_at IS NOT NULL
                  AND wizard_draft_remind_due_at <= ?
                  AND COALESCE(wizard_draft_reminded, 0) = 0
                  AND COALESCE(bot_blocked, 0) = 0
                ORDER BY wizard_draft_remind_due_at ASC
                LIMIT ?
                """,
                (now, lim),
            ).fetchall()
            out: list[int] = []
            for row in rows:
                uid = int(row["user_id"])
                cur = conn.execute(
                    """
                    UPDATE users
                    SET wizard_draft_reminded = 1,
                        wizard_draft_remind_due_at = NULL
                    WHERE user_id = ?
                      AND COALESCE(wizard_draft_reminded, 0) = 0
                    """,
                    (uid,),
                )
                if cur.rowcount > 0:
                    out.append(uid)
            return out

    def list_blocked_user_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT user_id FROM users WHERE COALESCE(bot_blocked, 0) = 1"
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def delete_user_data(self, user_id: int) -> bool:
        uid = int(user_id)
        with self._conn() as conn:
            if not conn.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (uid,)
            ).fetchone():
                return False
            sub_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM subscriptions WHERE owner_id = ?", (uid,)
                ).fetchall()
            ]
            if sub_ids:
                ph = ",".join("?" for _ in sub_ids)
                conn.execute(
                    f"DELETE FROM alert_share_tokens WHERE source_sub_id IN ({ph})",
                    sub_ids,
                )
                conn.execute(
                    f"DELETE FROM alert_history WHERE subscription_id IN ({ph})",
                    sub_ids,
                )
                conn.execute(
                    f"DELETE FROM alert_delivery_log WHERE subscription_id IN ({ph})",
                    sub_ids,
                )
            conn.execute(
                "DELETE FROM alert_history WHERE owner_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM alert_delivery_log WHERE owner_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM ai_subscription_log WHERE user_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM deleted_subscriptions_cart WHERE owner_id = ?", (uid,)
            )
            conn.execute("DELETE FROM subscriptions WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM twitch_sync WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM steam_sync WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM whisper_alerts WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM collab_alerts WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM follow_monitor_events WHERE owner_id = ?", (uid,))
            conn.execute(
                "DELETE FROM follow_monitor_followers WHERE owner_id = ?", (uid,)
            )
            conn.execute("DELETE FROM follow_monitor WHERE owner_id = ?", (uid,))
            conn.execute(
                "DELETE FROM channel_stats_samples WHERE owner_id = ?", (uid,)
            )
            conn.execute("DELETE FROM channel_stats_track WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM chat_auth WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM audio_watch WHERE owner_id = ?", (uid,))
            conn.execute("DELETE FROM chat_send_daily WHERE owner_id = ?", (uid,))
            conn.execute(
                "DELETE FROM user_beta_enrollments WHERE user_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM referral_credits WHERE referrer_id = ? OR invitee_id = ?",
                (uid, uid),
            )
            conn.execute(
                "DELETE FROM referral_withdrawals WHERE user_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM broadcast_feedback WHERE user_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM broadcast_deliveries WHERE user_id = ?", (uid,)
            )
            conn.execute(
                "DELETE FROM premium_channels WHERE owner_telegram_id = ?", (uid,)
            )
            conn.execute("DELETE FROM unreachable_chats WHERE chat_id = ?", (uid,))
            conn.execute(
                "UPDATE users SET referred_by = NULL WHERE referred_by = ?", (uid,)
            )
            conn.execute("DELETE FROM users WHERE user_id = ?", (uid,))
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
            ids = [
                int(r["user_id"])
                for r in conn.execute(
                    """
                    SELECT user_id FROM users
                    WHERE COALESCE(bot_blocked, 0) = 1
                      AND bot_blocked_at IS NOT NULL
                      AND bot_blocked_at <= ?
                    """,
                    (cutoff,),
                ).fetchall()
            ]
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
            ids = [
                int(r["user_id"])
                for r in conn.execute(
                    """
                    SELECT user_id FROM users
                    WHERE COALESCE(
                            last_interaction_at,
                            CAST(strftime('%s', first_seen) AS INTEGER),
                            0
                          ) <= ?
                      AND COALESCE(premium_permanent, 0) = 0
                      AND COALESCE(premium_stars_until, 0) <= ?
                      AND COALESCE(premium_trial_until, 0) <= ?
                    """,
                    (cutoff, now, now),
                ).fetchall()
                if int(r["user_id"]) not in keep
            ]
        removed = 0
        for uid in ids:
            if self.delete_user_data(uid):
                removed += 1
        return removed

    def set_chat_unreachable(self, chat_id: int, unreachable: bool) -> None:
        with self._conn() as conn:
            if unreachable:
                conn.execute(
                    """
                    INSERT INTO unreachable_chats (chat_id) VALUES (?)
                    ON CONFLICT(chat_id) DO NOTHING
                    """,
                    (chat_id,),
                )
            else:
                conn.execute(
                    "DELETE FROM unreachable_chats WHERE chat_id = ?",
                    (chat_id,),
                )

    def is_chat_unreachable(self, chat_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM unreachable_chats WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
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
        """Remember that an alert waits for a hand-written template.

        Returns True when a prompt should be sent (no identical request yet).
        ``event_key`` ties the prompt to one alert event (a stream id), so the
        next stream asks again even if this one is still unanswered.
        """
        key = (
            int(owner_id),
            int(sub_id),
            str(alert_type or "live"),
            int(bool(is_test)),
            str(event_key or ""),
        )
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id FROM manual_alert_requests
                WHERE owner_id = ? AND sub_id = ? AND alert_type = ?
                  AND is_test = ? AND event_key = ?
                """,
                key,
            ).fetchone()
            if row is not None:
                return False
            conn.execute(
                "DELETE FROM manual_alert_requests WHERE owner_id = ?", (key[0],)
            )
            conn.execute(
                """
                INSERT INTO manual_alert_requests
                    (owner_id, sub_id, alert_type, is_test, event_key,
                     stream_snapshot)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (*key, str(stream_snapshot or "")),
            )
            return True

    def get_manual_alert_request(self, owner_id: int) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM manual_alert_requests
                WHERE owner_id = ? ORDER BY id DESC LIMIT 1
                """,
                (int(owner_id),),
            ).fetchone()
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
            conn.execute(
                "DELETE FROM manual_alert_requests WHERE owner_id = ?",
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
            conn.execute(
                """
                UPDATE subscriptions
                SET manual_alert_text = ?, manual_alert_stream_id = ?
                WHERE id = ? AND owner_id = ?
                """,
                (str(text or ""), str(stream_id or ""), int(sub_id), int(owner_id)),
            )

    def pause_delivery_for_chat(self, chat_id: int) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE subscriptions
                SET enabled = 0, delivery_paused = 1
                WHERE chat_id = ? AND enabled = 1
                """,
                (chat_id,),
            )
            return int(cur.rowcount)

    def pause_delivery_for_subscription(self, sub_id: int) -> bool:
        """Pause one subscription (Discord dest — chat_id=0 must not mass-pause)."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE subscriptions
                SET enabled = 0, delivery_paused = 1
                WHERE id = ?
                """,
                (int(sub_id),),
            )
            return int(cur.rowcount) > 0

    def get_enabled_subscriptions_by_chat_id(
        self, chat_id: int
    ) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE chat_id = ? AND enabled = 1
                ORDER BY id
                """,
                (chat_id,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def list_delivery_paused_for_chat(self, chat_id: int) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE chat_id = ? AND COALESCE(delivery_paused, 0) = 1
                ORDER BY id
                """,
                (chat_id,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def clear_delivery_paused(self, sub_id: int, *, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE subscriptions
                SET delivery_paused = 0, enabled = ?
                WHERE id = ?
                """,
                (int(bool(enabled)), sub_id),
            )

    def get_notify_user_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM users
                UNION
                SELECT DISTINCT owner_id FROM subscriptions
                """
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def _update_recipients(self, pref_column: str) -> list[int]:
        # Missing users row → opt-in defaults (receive=1, blocked=0).
        if pref_column not in (
            "receive_bot_updates",
            "receive_availability_updates",
            "receive_other_updates",
            "receive_promo_updates",
        ):
            raise ValueError(f"invalid recipient pref: {pref_column}")
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT ids.uid AS user_id
                FROM (
                    SELECT user_id AS uid FROM users
                    UNION
                    SELECT owner_id AS uid FROM subscriptions
                ) AS ids
                LEFT JOIN users u ON u.user_id = ids.uid
                WHERE COALESCE(u.bot_blocked, 0) = 0
                  AND COALESCE(u.{pref_column}, 1) = 1
                """
            ).fetchall()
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
            row = conn.execute(
                "SELECT receive_bot_updates FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return True
        return bool(row["receive_bot_updates"])

    def set_receive_bot_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    receive_bot_updates = ?
                WHERE user_id = ?
                """,
                (int(enabled), user_id),
            )

    def get_receive_availability_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT receive_availability_updates FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return True
        return bool(row["receive_availability_updates"])

    def set_receive_availability_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    receive_availability_updates = ?
                WHERE user_id = ?
                """,
                (int(enabled), user_id),
            )

    def get_receive_other_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT receive_other_updates FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return True
        return bool(row["receive_other_updates"])

    def set_receive_other_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    receive_other_updates = ?
                WHERE user_id = ?
                """,
                (int(enabled), user_id),
            )

    def get_receive_promo_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT receive_promo_updates FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return True
        return bool(row["receive_promo_updates"])

    def set_receive_promo_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    receive_promo_updates = ?
                WHERE user_id = ?
                """,
                (int(enabled), user_id),
            )

    def get_receive_sync_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT receive_sync_updates FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return True
        return bool(row["receive_sync_updates"])

    def set_receive_sync_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    receive_sync_updates = ?
                WHERE user_id = ?
                """,
                (int(enabled), user_id),
            )

    def get_receive_beta_updates(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT receive_beta_updates FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return False
        return bool(row["receive_beta_updates"])

    def set_receive_beta_updates(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    receive_beta_updates = ?
                WHERE user_id = ?
                """,
                (int(enabled), user_id),
            )

    def get_beta_update_recipients(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT ids.uid AS user_id
                FROM (
                    SELECT user_id AS uid FROM users
                    UNION
                    SELECT owner_id AS uid FROM subscriptions
                ) AS ids
                LEFT JOIN users u ON u.user_id = ids.uid
                WHERE COALESCE(u.bot_blocked, 0) = 0
                  AND COALESCE(u.receive_beta_updates, 0) = 1
                """
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def get_notifications_paused_until(self, user_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT notifications_paused_until FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return 0
        return int(row["notifications_paused_until"] or 0)

    def set_notifications_paused_until(self, user_id: int, until_ts: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    notifications_paused_until = ?
                WHERE user_id = ?
                """,
                (int(until_ts), user_id),
            )

    def mark_template_typo_notice_sent(self, user_id: int) -> bool:
        """Return True when this call newly marks the owner (first notice)."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET template_typo_notice_sent = 1
                WHERE user_id = ?
                  AND COALESCE(template_typo_notice_sent, 0) = 0
                """,
                (user_id,),
            )
            return bool(cur.rowcount)

    def mark_topics_intro_sent(self, user_id: int) -> bool:
        """Return True when this call newly marks the one-time topics intro."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET topics_intro_sent = 1
                WHERE user_id = ?
                  AND COALESCE(topics_intro_sent, 0) = 0
                """,
                (user_id,),
            )
            return bool(cur.rowcount)

    def set_topics_intro_sent(self, user_id: int, sent: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users
                SET topics_intro_sent = ?
                WHERE user_id = ?
                """,
                (1 if sent else 0, user_id),
            )

    def get_global_ignore_keywords(self, user_id: int) -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT global_ignore_keywords FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return ""
        return str(row["global_ignore_keywords"] or "")

    def set_global_ignore_keywords(self, user_id: int, keywords: str) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    global_ignore_keywords = ?
                WHERE user_id = ?
                """,
                (str(keywords or ""), user_id),
            )

    def get_stream_alert_defaults(self, user_id: int) -> dict:
        from stream_alert_defaults import parse_stream_alert_defaults

        with self._conn() as conn:
            row = conn.execute(
                "SELECT stream_alert_defaults FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return parse_stream_alert_defaults("")
        return parse_stream_alert_defaults(row["stream_alert_defaults"])

    def set_stream_alert_defaults(self, user_id: int, defaults: dict) -> None:
        from stream_alert_defaults import dump_stream_alert_defaults

        raw = dump_stream_alert_defaults(defaults)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    stream_alert_defaults = ?
                WHERE user_id = ?
                """,
                (raw, user_id),
            )

    def resync_bound_stream_alert_defaults(self, user_id: int) -> int:
        """Re-apply saved defaults onto subscriptions with use_stream_defaults."""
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
            row = conn.execute(
                "SELECT global_ignore_igdb FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return []
        return parse_ignore_igdb_entries(row["global_ignore_igdb"])

    def set_global_ignore_igdb(self, user_id: int, entries: list[dict]) -> None:
        from twitch import dump_ignore_igdb_entries

        payload = dump_ignore_igdb_entries(entries)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    global_ignore_igdb = ?
                WHERE user_id = ?
                """,
                (payload, user_id),
            )

    def get_advanced_mode_setting(self, user_id: int) -> bool | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT advanced_mode FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None or row["advanced_mode"] is None:
            return None
        return bool(row["advanced_mode"])

    def set_advanced_mode_setting(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    advanced_mode = ?
                WHERE user_id = ?
                """,
                (1 if enabled else 0, user_id),
            )

    def is_message_draft_enabled(self, user_id: int) -> bool:
        """Progressive sendMessageDraft; default on when unset."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT message_draft FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None or row["message_draft"] is None:
            return True
        return bool(row["message_draft"])

    def get_knockads_last_ad_at(self, user_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT knockads_last_ad_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None or row["knockads_last_ad_at"] is None:
            return 0
        return int(row["knockads_last_ad_at"] or 0)

    def mark_knockads_ad_sent(self, user_id: int, sent_at: int | None = None) -> None:
        import time as _time

        ts = int(sent_at if sent_at is not None else _time.time())
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET knockads_last_ad_at = ?
                WHERE user_id = ?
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
            rows = conn.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(bot_blocked, 0) = 0
                  AND COALESCE(knockads_last_ad_at, 0) < ?
                  AND COALESCE(last_interaction_at, 0) >= ?
                ORDER BY last_interaction_at DESC
                LIMIT ?
                """,
                (int(day_start_unix), int(min_interaction_unix), lim),
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def ensure_knockads_creative(
        self, fingerprint: str, payload: str
    ) -> dict[str, Any]:
        import time as _time

        fp = str(fingerprint or "").strip()
        now = int(_time.time())
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO knockads_creatives
                    (fingerprint, status, payload, created_at)
                VALUES (?, 'pending', ?, ?)
                """,
                (fp, str(payload), now),
            )
            created = cur.rowcount == 1
            row = conn.execute(
                """
                SELECT id, fingerprint, status, payload, notified_at
                FROM knockads_creatives WHERE fingerprint = ?
                """,
                (fp,),
            ).fetchone()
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
            row = conn.execute(
                """
                SELECT id, fingerprint, status, payload, notified_at
                FROM knockads_creatives WHERE id = ?
                """,
                (int(creative_id),),
            ).fetchone()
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
            conn.execute(
                """
                UPDATE knockads_creatives SET notified_at = ?
                WHERE id = ? AND notified_at = 0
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
            cur = conn.execute(
                """
                UPDATE knockads_creatives
                SET status = ?, decided_at = ?, decided_by = ?
                WHERE id = ? AND status = 'pending'
                """,
                (wanted, now, int(decided_by), int(creative_id)),
            )
            if cur.rowcount == 1:
                return wanted
            row = conn.execute(
                "SELECT status FROM knockads_creatives WHERE id = ?",
                (int(creative_id),),
            ).fetchone()
        if row is None:
            return None
        return str(row["status"])

    def set_message_draft_enabled(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    message_draft = ?
                WHERE user_id = ?
                """,
                (1 if enabled else 0, user_id),
            )

    def is_topics_enabled(self, user_id: int) -> bool:
        """Private-chat alert topics; on for new users, opt-in for legacy."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT topics_enabled FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None or row["topics_enabled"] is None:
            return False
        return bool(row["topics_enabled"])

    def set_topics_enabled(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    topics_enabled = ?
                WHERE user_id = ?
                """,
                (1 if enabled else 0, user_id),
            )

    def is_premium_label_enabled(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT premium_label_enabled FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return False
        return bool(row["premium_label_enabled"])

    def set_premium_label_enabled(self, user_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_label_enabled = ?
                WHERE user_id = ?
                """,
                (1 if enabled else 0, int(user_id)),
            )

    def list_users_with_premium_label_enabled(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(premium_label_enabled, 0) = 1
                """
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def get_user_topic_thread(self, user_id: int, topic_key: str) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT message_thread_id FROM user_topic_threads
                WHERE user_id = ? AND topic_key = ?
                """,
                (user_id, topic_key),
            ).fetchone()
        if row is None:
            return None
        return int(row["message_thread_id"])

    def set_user_topic_thread(
        self, user_id: int, topic_key: str, message_thread_id: int
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO user_topic_threads (user_id, topic_key, message_thread_id)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, topic_key) DO UPDATE SET
                    message_thread_id = excluded.message_thread_id
                """,
                (user_id, topic_key, int(message_thread_id)),
            )

    def clear_user_topic_thread(self, user_id: int, topic_key: str) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                DELETE FROM user_topic_threads
                WHERE user_id = ? AND topic_key = ?
                """,
                (user_id, topic_key),
            )

    def clear_user_topic_threads(self, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM user_topic_threads WHERE user_id = ?",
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
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO dm_topic_user_messages
                    (chat_id, thread_id, message_id, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(chat_id), int(thread_id), int(message_id), now),
            )
            if cap > 0:
                rows = conn.execute(
                    """
                    SELECT message_id FROM dm_topic_user_messages
                    WHERE chat_id = ? AND thread_id = ?
                    ORDER BY created_at ASC, message_id ASC
                    """,
                    (int(chat_id), int(thread_id)),
                ).fetchall()
                excess = len(rows) - int(cap)
                if excess > 0:
                    for row in rows[:excess]:
                        conn.execute(
                            """
                            DELETE FROM dm_topic_user_messages
                            WHERE chat_id = ? AND thread_id = ? AND message_id = ?
                            """,
                            (int(chat_id), int(thread_id), int(row["message_id"])),
                        )

    def list_dm_topic_user_messages(
        self, chat_id: int, thread_id: int
    ) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT message_id FROM dm_topic_user_messages
                WHERE chat_id = ? AND thread_id = ?
                ORDER BY created_at ASC, message_id ASC
                """,
                (int(chat_id), int(thread_id)),
            ).fetchall()
        return [int(r["message_id"]) for r in rows]

    def remove_dm_topic_user_message(
        self, chat_id: int, thread_id: int, message_id: int
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                DELETE FROM dm_topic_user_messages
                WHERE chat_id = ? AND thread_id = ? AND message_id = ?
                """,
                (int(chat_id), int(thread_id), int(message_id)),
            )

    def list_due_dm_topic_user_messages(
        self, older_than: datetime
    ) -> list[tuple[int, int, int]]:
        cutoff = older_than.astimezone(timezone.utc).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT chat_id, thread_id, message_id
                FROM dm_topic_user_messages
                WHERE created_at <= ?
                ORDER BY created_at ASC, message_id ASC
                """,
                (cutoff,),
            ).fetchall()
        return [
            (int(r["chat_id"]), int(r["thread_id"]), int(r["message_id"]))
            for r in rows
        ]

    def clear_dm_topic_user_messages(self) -> None:
        """Test helper — wipe all stashed private alert-topic user messages."""
        with self._conn() as conn:
            conn.execute("DELETE FROM dm_topic_user_messages")

    def get_streamer_topic(
        self, user_id: int, twitch_user_id: str
    ) -> dict | None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT user_id, twitch_user_id, twitch_login, message_thread_id,
                       enabled, icon_emoji, icon_custom_emoji_id
                FROM user_streamer_topics
                WHERE user_id = ? AND twitch_user_id = ?
                """,
                (user_id, tid),
            ).fetchone()
        if row is None:
            return None
        return dict(row)

    def list_streamer_topics(self, user_id: int) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id, twitch_user_id, twitch_login, message_thread_id,
                       enabled, icon_emoji, icon_custom_emoji_id
                FROM user_streamer_topics
                WHERE user_id = ?
                ORDER BY twitch_login, twitch_user_id
                """,
                (user_id,),
            ).fetchall()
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
            conn.execute(
                """
                INSERT INTO user_streamer_topics (
                    user_id, twitch_user_id, twitch_login, message_thread_id,
                    enabled, icon_emoji, icon_custom_emoji_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, twitch_user_id) DO UPDATE SET
                    twitch_login = excluded.twitch_login,
                    message_thread_id = excluded.message_thread_id,
                    enabled = excluded.enabled,
                    icon_emoji = excluded.icon_emoji,
                    icon_custom_emoji_id = excluded.icon_custom_emoji_id
                """,
                (user_id, tid, login, thread, 1 if en else 0, emoji, custom),
            )

    def set_streamer_topic_enabled(
        self, user_id: int, twitch_user_id: str, enabled: bool
    ) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        existing = self.get_streamer_topic(user_id, tid)
        if existing is None:
            self.upsert_streamer_topic(user_id, tid, enabled=enabled)
            return
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE user_streamer_topics
                SET enabled = ?
                WHERE user_id = ? AND twitch_user_id = ?
                """,
                (1 if enabled else 0, user_id, tid),
            )

    def clear_streamer_topic_thread(
        self, user_id: int, twitch_user_id: str
    ) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE user_streamer_topics
                SET message_thread_id = NULL, enabled = 0
                WHERE user_id = ? AND twitch_user_id = ?
                """,
                (user_id, tid),
            )

    def delete_streamer_topic(self, user_id: int, twitch_user_id: str) -> None:
        tid = str(twitch_user_id or "").strip()
        if not tid:
            return
        with self._conn() as conn:
            conn.execute(
                """
                DELETE FROM user_streamer_topics
                WHERE user_id = ? AND twitch_user_id = ?
                """,
                (user_id, tid),
            )

    def count_enabled_streamer_topics(self, user_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM user_streamer_topics
                WHERE user_id = ? AND enabled != 0
                  AND message_thread_id IS NOT NULL
                """,
                (user_id,),
            ).fetchone()
        return int(row["n"] if row else 0)

    def owner_has_advanced_subscription_options(self, owner_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 AS ok FROM subscriptions
                WHERE owner_id = ?
                  AND (
                    TRIM(COALESCE(ignore_keywords, '')) != ''
                    OR COALESCE(use_global_ignore, 0) != 0
                    OR COALESCE(delay_minutes, 0) > 0
                    OR COALESCE(suppress_repeat_minutes, 0) > 0
                    OR COALESCE(delete_previous, 0) != 0
                    OR COALESCE(pin_message, 0) != 0
                  )
                LIMIT 1
                """,
                (owner_id,),
            ).fetchone()
        return row is not None

    def get_saved_schedule(self, user_id: int) -> tuple[int | None, int | None]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT saved_schedule_hour, saved_schedule_minute FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return None, None
        return row["saved_schedule_hour"], row["saved_schedule_minute"]

    def set_saved_schedule(self, user_id: int, hour: int, minute: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    saved_schedule_hour = ?,
                    saved_schedule_minute = ?
                WHERE user_id = ?
                """,
                (hour, minute, user_id),
            )

    def get_schedule_utc_offset_minutes(self, user_id: int) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT schedule_utc_offset_minutes FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row or row["schedule_utc_offset_minutes"] is None:
            return None
        return int(row["schedule_utc_offset_minutes"])

    def set_schedule_utc_offset_minutes(self, user_id: int, offset_minutes: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    schedule_utc_offset_minutes = ?
                WHERE user_id = ?
                """,
                (int(offset_minutes), user_id),
            )

    def set_vacation_auto_exit_at(self, user_id: int, exit_at: str | None) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    vacation_auto_exit_at = ?
                WHERE user_id = ?
                """,
                (exit_at, user_id),
            )

    def get_vacation_auto_exit_at(self, user_id: int) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT vacation_auto_exit_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        val = row["vacation_auto_exit_at"]
        return str(val) if val else None

    def set_vacation_ends_at(self, user_id: int, ends_at: str | None) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    vacation_ends_at = ?
                WHERE user_id = ?
                """,
                (ends_at, user_id),
            )

    def get_vacation_ends_at(self, user_id: int) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT vacation_ends_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        val = row["vacation_ends_at"]
        return str(val) if val else None

    def set_schedule_twitch_user_id(self, user_id: int, twitch_user_id: str | None) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    schedule_twitch_user_id = ?
                WHERE user_id = ?
                """,
                ((twitch_user_id or "").strip(), user_id),
            )

    def get_schedule_twitch_user_id(self, user_id: int) -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT schedule_twitch_user_id FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return ""
        return str(row["schedule_twitch_user_id"] or "").strip()

    def get_due_vacation_auto_exits(self, now_iso: str) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM users
                WHERE vacation_auto_exit_at IS NOT NULL
                  AND vacation_auto_exit_at != ''
                  AND vacation_auto_exit_at <= ?
                """,
                (now_iso,),
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def has_any_vacation_auto_exit(self) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM users
                WHERE vacation_auto_exit_at IS NOT NULL
                  AND vacation_auto_exit_at != ''
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def set_deferred_schedule_publish(
        self, user_id: int, payload: dict, at_iso: str
    ) -> None:
        blob = json.dumps(payload if isinstance(payload, dict) else {}, ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    deferred_schedule_publish_json = ?,
                    deferred_schedule_at = ?
                WHERE user_id = ?
                """,
                (blob, str(at_iso or ""), user_id),
            )

    def clear_deferred_schedule_publish(self, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    deferred_schedule_publish_json = '',
                    deferred_schedule_at = NULL
                WHERE user_id = ?
                """,
                (user_id,),
            )

    def get_deferred_schedule_publish(
        self, user_id: int
    ) -> tuple[dict, str] | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT deferred_schedule_publish_json, deferred_schedule_at
                FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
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
            rows = conn.execute(
                """
                SELECT user_id, deferred_schedule_at FROM users
                WHERE deferred_schedule_at IS NOT NULL
                  AND deferred_schedule_at != ''
                  AND deferred_schedule_publish_json IS NOT NULL
                  AND deferred_schedule_publish_json != ''
                """
            ).fetchall()
        return [(int(r["user_id"]), str(r["deferred_schedule_at"])) for r in rows]

    def get_due_deferred_schedule_publishes(
        self, now_iso: str
    ) -> list[tuple[int, dict]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id, deferred_schedule_publish_json FROM users
                WHERE deferred_schedule_at IS NOT NULL
                  AND deferred_schedule_at != ''
                  AND deferred_schedule_at <= ?
                  AND deferred_schedule_publish_json IS NOT NULL
                  AND deferred_schedule_publish_json != ''
                """,
                (now_iso,),
            ).fetchall()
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
            row = conn.execute(
                """
                SELECT 1 FROM users
                WHERE deferred_schedule_at IS NOT NULL
                  AND deferred_schedule_at != ''
                  AND deferred_schedule_publish_json IS NOT NULL
                  AND deferred_schedule_publish_json != ''
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def get_schedule_utc_offsets_for_users(
        self, user_ids: list[int]
    ) -> dict[int, int | None]:
        if not user_ids:
            return {}
        unique = list(dict.fromkeys(int(uid) for uid in user_ids))
        out: dict[int, int | None] = {uid: None for uid in unique}
        placeholders = ",".join("?" for _ in unique)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT user_id, schedule_utc_offset_minutes
                FROM users WHERE user_id IN ({placeholders})
                """,
                unique,
            ).fetchall()
        for row in rows:
            val = row["schedule_utc_offset_minutes"]
            out[int(row["user_id"])] = int(val) if val is not None else None
        return out

    def record_broadcast_offset_sent(
        self, broadcast_id: int, utc_offset_minutes: int, sent: int
    ) -> None:
        off = int(utc_offset_minutes)
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT sent_utc_offsets, sent_count
                FROM scheduled_broadcasts
                WHERE id = ? AND sent_at IS NULL
                """,
                (broadcast_id,),
            ).fetchone()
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
            conn.execute(
                """
                UPDATE scheduled_broadcasts
                SET sent_utc_offsets = ?,
                    sent_count = COALESCE(sent_count, 0) + ?
                WHERE id = ?
                """,
                (",".join(parts), int(sent), broadcast_id),
            )

    def get_broadcast_sent_offsets(self, broadcast_id: int) -> set[int]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT sent_utc_offsets FROM scheduled_broadcasts WHERE id = ?",
                (broadcast_id,),
            ).fetchone()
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
            conn.execute(
                """
                UPDATE scheduled_broadcasts
                SET sent_utc_offsets = '', sent_count = 0
                WHERE id = ? AND sent_at IS NULL
                """,
                (broadcast_id,),
            )

    def get_broadcast_sent_count(self, broadcast_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT sent_count FROM scheduled_broadcasts WHERE id = ?",
                (broadcast_id,),
            ).fetchone()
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
            row = conn.execute(
                "SELECT watch_prefs FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return []
        return parse_watch_filters(row["watch_prefs"])

    def set_watch_filters(self, user_id: int, filters: list[WatchFilter]) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    watch_prefs = ?
                WHERE user_id = ?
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
            row = conn.execute(
                """
                SELECT COUNT(*) AS c FROM subscriptions
                WHERE owner_id = ? AND enabled = 1 AND is_demo = ?
                """,
                (owner_id, int(bool(demo))),
            ).fetchone()
        return int(row["c"])

    def delete_demo_subscriptions(self, owner_id: int) -> int:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id FROM subscriptions WHERE owner_id = ? AND is_demo = 1",
                (owner_id,),
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"DELETE FROM alert_share_tokens WHERE source_sub_id IN ({placeholders})",
                    ids,
                )
                conn.execute(
                    f"DELETE FROM alert_history WHERE subscription_id IN ({placeholders})",
                    ids,
                )
                conn.execute(
                    f"DELETE FROM alert_delivery_log WHERE subscription_id IN ({placeholders})",
                    ids,
                )
            conn.execute(
                "DELETE FROM deleted_subscriptions_cart WHERE owner_id = ? AND is_demo = 1",
                (owner_id,),
            )
            cur = conn.execute(
                "DELETE FROM subscriptions WHERE owner_id = ? AND is_demo = 1",
                (owner_id,),
            )
        return int(cur.rowcount)

    def get_premium_status(self, user_id: int):
        from premium import PremiumStatus, parse_premium_features_blob

        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT premium_permanent, premium_stars_until, premium_stars_charge_id,
                       premium_stars_canceled, premium_twitch_active, premium_twitch_user_id,
                       COALESCE(premium_trial_until, 0) AS premium_trial_until,
                       COALESCE(premium_trial_used, 0) AS premium_trial_used,
                       COALESCE(premium_features, '') AS premium_features,
                       COALESCE(premium_stars_grace_until, 0) AS premium_stars_grace_until
                FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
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
            if touch_paid_at:
                conn.execute(
                    """
                    UPDATE users SET
                        premium_stars_charge_id = ?,
                        premium_stars_until = ?,
                        premium_stars_canceled = ?,
                        premium_stars_paid_at = datetime('now')
                    WHERE user_id = ?
                    """,
                    (charge_id, int(until_unix), int(bool(canceled)), user_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE users SET
                        premium_stars_charge_id = ?,
                        premium_stars_until = ?,
                        premium_stars_canceled = ?
                    WHERE user_id = ?
                    """,
                    (charge_id, int(until_unix), int(bool(canceled)), user_id),
                )

    def set_premium_stars_canceled(self, user_id: int, canceled: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_stars_canceled = ?
                WHERE user_id = ?
                """,
                (int(bool(canceled)), user_id),
            )

    def set_premium_permanent(self, user_id: int, permanent: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_permanent = ?
                WHERE user_id = ?
                """,
                (int(bool(permanent)), user_id),
            )

    def clear_premium(self, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_permanent = 0,
                    premium_stars_charge_id = '',
                    premium_stars_until = 0,
                    premium_stars_canceled = 1,
                    premium_stars_grace_until = 0,
                    premium_stars_pay_reminded_until = 0,
                    premium_feat_pay_reminded = '{}',
                    premium_trial_until = 0,
                    premium_features = '',
                    premium_twitch_active = 0,
                    premium_twitch_user_id = '',
                    premium_twitch_refresh = '',
                    premium_twitch_checked_at = NULL
                WHERE user_id = ?
                """,
                (user_id,),
            )

    def set_premium_trial(
        self, user_id: int, *, until_unix: int, used: bool = True
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_trial_until = ?,
                    premium_trial_used = ?
                WHERE user_id = ?
                """,
                (int(until_unix), int(bool(used)), user_id),
            )

    def expire_premium_trial(self, user_id: int) -> int:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET premium_trial_until = 0
                WHERE user_id = ?
                """,
                (user_id,),
            )
            cur = conn.execute(
                """
                UPDATE subscriptions
                SET enabled = 0, trial_paused = 1
                WHERE owner_id = ? AND enabled = 1 AND COALESCE(is_demo, 0) = 0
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
            conn.execute(
                """
                UPDATE users SET
                    premium_features = ?,
                    premium_stars_paid_at = datetime('now')
                WHERE user_id = ?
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
            conn.execute(
                """
                UPDATE users SET
                    premium_features = ?
                WHERE user_id = ?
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
            conn.execute(
                """
                UPDATE users SET
                    premium_features = ?
                WHERE user_id = ?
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

        checked = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        enc = encrypt_secret(refresh_token) if refresh_token else None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT premium_twitch_user_id, premium_twitch_refresh FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            uid = twitch_user_id if twitch_user_id is not None else (
                (row["premium_twitch_user_id"] if row else "") or ""
            )
            ref = enc if enc is not None else ((row["premium_twitch_refresh"] if row else "") or "")
            conn.execute(
                """
                UPDATE users SET
                    premium_twitch_active = ?,
                    premium_twitch_user_id = ?,
                    premium_twitch_refresh = ?,
                    premium_twitch_checked_at = ?
                WHERE user_id = ?
                """,
                (int(bool(active)), uid, ref, checked, user_id),
            )

    def set_premium_twitch_refresh(self, user_id: int, refresh_token: str) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token)
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_twitch_refresh = ?
                WHERE user_id = ?
                """,
                (enc, user_id),
            )

    def get_premium_twitch_refresh(self, user_id: int) -> str | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT premium_twitch_refresh FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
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
            conn.execute(
                """
                UPDATE users SET
                    premium_twitch_needs_reauth = ?
                WHERE user_id = ?
                """,
                (int(bool(needs)), user_id),
            )

    def get_premium_twitch_needs_reauth(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT premium_twitch_needs_reauth FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if not row:
            return False
        try:
            return bool(row["premium_twitch_needs_reauth"])
        except (KeyError, IndexError, TypeError):
            return False

    def get_premium_twitch_grace_until(self, user_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT premium_twitch_grace_until FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if not row:
            return 0
        try:
            return int(row["premium_twitch_grace_until"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return 0

    def set_premium_twitch_grace_until(self, user_id: int, until_unix: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET premium_twitch_grace_until = ? WHERE user_id = ?
                """,
                (max(0, int(until_unix)), user_id),
            )

    def get_premium_stars_grace_until(self, user_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT premium_stars_grace_until FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if not row:
            return 0
        try:
            return int(row["premium_stars_grace_until"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return 0

    def set_premium_stars_grace_until(self, user_id: int, until_unix: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET premium_stars_grace_until = ? WHERE user_id = ?
                """,
                (max(0, int(until_unix)), user_id),
            )

    def get_premium_stars_pay_reminded_until(self, user_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT premium_stars_pay_reminded_until FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if not row:
            return 0
        try:
            return int(row["premium_stars_pay_reminded_until"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            return 0

    def set_premium_stars_pay_reminded_until(self, user_id: int, until_unix: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET premium_stars_pay_reminded_until = ? WHERE user_id = ?
                """,
                (max(0, int(until_unix)), user_id),
            )

    def get_premium_feat_pay_reminded(self, user_id: int) -> dict[str, int]:
        import json

        with self._conn() as conn:
            row = conn.execute(
                "SELECT premium_feat_pay_reminded FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return {}
        keys = row.keys()
        raw = (
            row["premium_feat_pay_reminded"]
            if "premium_feat_pay_reminded" in keys
            else "{}"
        )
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
            conn.execute(
                """
                UPDATE users SET premium_feat_pay_reminded = ? WHERE user_id = ?
                """,
                (json.dumps(clean, ensure_ascii=False), user_id),
            )

    def get_premium_trial_offer_sent(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT premium_trial_offer_sent FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return False
        try:
            return bool(row["premium_trial_offer_sent"])
        except (KeyError, IndexError, TypeError):
            return False

    def set_premium_trial_offer_sent(self, user_id: int, sent: bool = True) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET premium_trial_offer_sent = ? WHERE user_id = ?
                """,
                (int(bool(sent)), user_id),
            )

    def set_premium_pay_started(
        self, user_id: int, *, kind: str, at_unix: int
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_pay_started_at = ?,
                    premium_pay_started_kind = ?,
                    premium_pay_abandon_reminded = 0
                WHERE user_id = ?
                """,
                (max(0, int(at_unix)), str(kind or "")[:64], user_id),
            )

    def clear_premium_pay_started(self, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    premium_pay_started_at = 0,
                    premium_pay_started_kind = '',
                    premium_pay_abandon_reminded = 0
                WHERE user_id = ?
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
            rows = conn.execute(
                """
                SELECT user_id, COALESCE(premium_pay_started_kind, '') AS kind
                FROM users
                WHERE COALESCE(premium_pay_started_at, 0) > 0
                  AND COALESCE(premium_pay_started_at, 0) <= ?
                  AND COALESCE(premium_pay_abandon_reminded, 0) = 0
                  AND COALESCE(bot_blocked, 0) = 0
                ORDER BY user_id
                """,
                (cutoff,),
            ).fetchall()
            out: list[tuple[int, str]] = []
            for row in rows:
                uid = int(row["user_id"])
                kind = str(row["kind"] or "")
                conn.execute(
                    """
                    UPDATE users SET premium_pay_abandon_reminded = 1
                    WHERE user_id = ? AND COALESCE(premium_pay_abandon_reminded, 0) = 0
                    """,
                    (uid,),
                )
                out.append((uid, kind))
            return out

    def list_users_with_premium_features(self) -> list[tuple[int, str]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id, COALESCE(premium_features, '') AS premium_features
                FROM users
                WHERE COALESCE(premium_features, '') NOT IN ('', '{}')
                """
            ).fetchall()
        return [(int(r["user_id"]), str(r["premium_features"] or "")) for r in rows]

    def list_channel_pay_reminder_candidates(
        self, *, now_unix: int | None = None, within_seconds: int = 86400
    ) -> list[tuple[int, str, str, int, bool]]:
        from datetime import datetime, timezone

        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        horizon = now + max(0, int(within_seconds))
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_telegram_id, twitch_user_id, twitch_login,
                       until_unix, canceled
                FROM premium_channels
                WHERE until_unix > ?
                  AND until_unix <= ?
                  AND COALESCE(pay_reminded_until, 0) != until_unix
                ORDER BY until_unix, owner_telegram_id
                """,
                (now, horizon),
            ).fetchall()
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
            conn.execute(
                """
                UPDATE premium_channels
                SET pay_reminded_until = ?
                WHERE twitch_user_id = ?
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
            rows = conn.execute(
                """
                SELECT user_id, COALESCE(premium_stars_until, 0) AS premium_stars_until
                FROM users
                WHERE COALESCE(premium_permanent, 0) = 0
                  AND COALESCE(premium_stars_until, 0) > ?
                  AND COALESCE(premium_stars_until, 0) <= ?
                  AND COALESCE(premium_stars_pay_reminded_until, 0)
                      != COALESCE(premium_stars_until, 0)
                ORDER BY premium_stars_until, user_id
                """,
                (now, horizon),
            ).fetchall()
        return [(int(r["user_id"]), int(r["premium_stars_until"])) for r in rows]

    def list_expired_stars_user_ids(self, *, now_unix: int | None = None) -> list[int]:
        now = int(
            now_unix
            if now_unix is not None
            else datetime.now(timezone.utc).timestamp()
        )
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(premium_permanent, 0) = 0
                  AND (
                    (
                      COALESCE(premium_stars_until, 0) > 0
                      AND COALESCE(premium_stars_until, 0) <= ?
                    )
                    OR (
                      COALESCE(premium_stars_grace_until, 0) > 0
                      AND COALESCE(premium_stars_grace_until, 0) <= ?
                    )
                  )
                ORDER BY user_id
                """,
                (now, now),
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    def list_premium_twitch_user_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id FROM users
                WHERE COALESCE(premium_twitch_refresh, '') != ''
                   OR COALESCE(premium_twitch_active, 0) = 1
                """
            ).fetchall()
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
            cur = conn.execute(
                """
                INSERT INTO scheduled_broadcasts
                    (msg_type, text, scheduled_at, created_by, recipient_ids,
                     pin_message)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_type,
                    text,
                    scheduled_at,
                    created_by,
                    recipient_ids or "",
                    int(bool(pin_message)),
                ),
            )
            return int(cur.lastrowid)

    def get_unsent_scheduled_broadcasts(self) -> list[ScheduledBroadcast]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, 0) AS pin_message
                FROM scheduled_broadcasts
                WHERE sent_at IS NULL
                ORDER BY scheduled_at
                """
            ).fetchall()
        return [_scheduled_broadcast_from_row(r) for r in rows]

    def get_pending_scheduled_broadcasts(self) -> list[ScheduledBroadcast]:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, 0) AS pin_message
                FROM scheduled_broadcasts
                WHERE sent_at IS NULL AND scheduled_at <= ?
                ORDER BY scheduled_at
                """,
                (now,),
            ).fetchall()
        return [_scheduled_broadcast_from_row(r) for r in rows]

    def get_scheduled_broadcast(self, broadcast_id: int) -> ScheduledBroadcast | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, 0) AS pin_message
                FROM scheduled_broadcasts
                WHERE id = ? AND sent_at IS NULL
                """,
                (broadcast_id,),
            ).fetchone()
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
            updates.append(f"{key} = ?")
            values.append(value)
        if not updates:
            return self.get_scheduled_broadcast(broadcast_id) is not None
        values.append(broadcast_id)
        with self._conn() as conn:
            cur = conn.execute(
                f"UPDATE scheduled_broadcasts SET {', '.join(updates)} "
                "WHERE id = ? AND sent_at IS NULL",
                values,
            )
        return cur.rowcount > 0

    def delete_scheduled_broadcast(self, broadcast_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM scheduled_broadcasts WHERE id = ? AND sent_at IS NULL",
                (broadcast_id,),
            )
        return cur.rowcount > 0

    def mark_scheduled_broadcast_sent(self, broadcast_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                "UPDATE scheduled_broadcasts SET sent_at = ? WHERE id = ?",
                (now, broadcast_id),
            )

    def get_sent_broadcasts(self, *, retention_days: int = 30) -> list[ScheduledBroadcast]:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=int(retention_days))
        ).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, msg_type, text, scheduled_at, created_by,
                       COALESCE(recipient_ids, '') AS recipient_ids,
                       COALESCE(sent_utc_offsets, '') AS sent_utc_offsets,
                       COALESCE(sent_count, 0) AS sent_count,
                       COALESCE(pin_message, 0) AS pin_message,
                       sent_at
                FROM scheduled_broadcasts
                WHERE sent_at IS NOT NULL AND sent_at >= ?
                ORDER BY sent_at ASC
                """,
                (cutoff,),
            ).fetchall()
        return [_scheduled_broadcast_from_row(r) for r in rows]

    def purge_old_sent_broadcasts(self, *, retention_days: int = 30) -> int:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=int(retention_days))
        ).isoformat()
        with self._conn() as conn:
            old_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM scheduled_broadcasts WHERE sent_at IS NOT NULL AND sent_at < ?",
                    (cutoff,),
                ).fetchall()
            ]
            if not old_ids:
                return 0
            placeholders = ",".join("?" * len(old_ids))
            conn.execute(
                f"DELETE FROM broadcast_feedback WHERE broadcast_id IN ({placeholders})",
                old_ids,
            )
            conn.execute(
                f"DELETE FROM broadcast_deliveries WHERE broadcast_id IN ({placeholders})",
                old_ids,
            )
            cur = conn.execute(
                f"DELETE FROM scheduled_broadcasts WHERE id IN ({placeholders})",
                old_ids,
            )
        return int(cur.rowcount)

    def purge_stale_log_tables(self) -> dict[str, int]:
        from config import (
            AI_SUBSCRIPTION_LOG_DAYS,
            ALERT_DELIVERY_LOG_DAYS,
            CHAT_SEND_DAILY_RETENTION_DAYS,
            DROP_SEEN_RETENTION_DAYS,
            FOLLOW_MONITOR_EVENTS_RETENTION_DAYS,
        )
        from premium import ALERT_HISTORY_PREMIUM_DAYS, DELETED_SUBSCRIPTIONS_CART_MAX_DAYS

        now = datetime.now(timezone.utc)
        removed: dict[str, int] = {}

        def _cutoff(days: int) -> str:
            return (now - timedelta(days=int(days))).isoformat()

        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM alert_history WHERE sent_at < ?",
                (_cutoff(ALERT_HISTORY_PREMIUM_DAYS),),
            )
            removed["alert_history"] = int(cur.rowcount or 0)

            cur = conn.execute(
                "DELETE FROM alert_delivery_log WHERE sent_at < ?",
                (_cutoff(ALERT_DELIVERY_LOG_DAYS),),
            )
            removed["alert_delivery_log"] = int(cur.rowcount or 0)

            cur = conn.execute(
                "DELETE FROM ai_subscription_log WHERE created_at < ?",
                (_cutoff(AI_SUBSCRIPTION_LOG_DAYS),),
            )
            removed["ai_subscription_log"] = int(cur.rowcount or 0)

            cur = conn.execute(
                "DELETE FROM deleted_subscriptions_cart WHERE deleted_at < ?",
                (_cutoff(DELETED_SUBSCRIPTIONS_CART_MAX_DAYS),),
            )
            removed["deleted_subscriptions_cart"] = int(cur.rowcount or 0)

            cur = conn.execute(
                "DELETE FROM follow_monitor_events WHERE detected_at < ?",
                (_cutoff(FOLLOW_MONITOR_EVENTS_RETENTION_DAYS),),
            )
            removed["follow_monitor_events"] = int(cur.rowcount or 0)

            for table in (
                "drop_campaign_seen",
                "drop_claim_seen",
                "drop_stream_seen",
            ):
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE first_seen_at < ?",
                    (_cutoff(DROP_SEEN_RETENTION_DAYS),),
                )
                removed[table] = int(cur.rowcount or 0)

            day_cutoff = (
                now - timedelta(days=int(CHAT_SEND_DAILY_RETENTION_DAYS))
            ).date().isoformat()
            cur = conn.execute(
                "DELETE FROM chat_send_daily WHERE day < ?",
                (day_cutoff,),
            )
            removed["chat_send_daily"] = int(cur.rowcount or 0)

        return {k: v for k, v in removed.items() if v > 0}

    def add_broadcast_delivery(
        self, broadcast_id: int, user_id: int, message_id: int
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO broadcast_deliveries (broadcast_id, user_id, message_id)
                VALUES (?, ?, ?)
                ON CONFLICT(broadcast_id, user_id) DO UPDATE SET message_id = excluded.message_id
                """,
                (broadcast_id, user_id, message_id),
            )

    def get_broadcast_deliveries(
        self, broadcast_id: int
    ) -> list[tuple[int, int]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT user_id, message_id FROM broadcast_deliveries
                WHERE broadcast_id = ?
                """,
                (broadcast_id,),
            ).fetchall()
        return [(int(r["user_id"]), int(r["message_id"])) for r in rows]

    def get_broadcast_feedback_vote(
        self, broadcast_id: int, user_id: int
    ) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT vote FROM broadcast_feedback
                WHERE broadcast_id = ? AND user_id = ?
                """,
                (broadcast_id, user_id),
            ).fetchone()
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
            # INSERT … SELECT avoids FK / orphan writes when retention purge
            # already deleted scheduled_broadcasts but Telegram still shows 👍/👎.
            cur = conn.execute(
                """
                INSERT INTO broadcast_feedback (broadcast_id, user_id, vote)
                SELECT ?, ?, ?
                WHERE EXISTS (
                    SELECT 1 FROM scheduled_broadcasts WHERE id = ?
                )
                ON CONFLICT(broadcast_id, user_id) DO UPDATE SET vote = excluded.vote
                """,
                (broadcast_id, user_id, vote, broadcast_id),
            )
            return cur.rowcount > 0

    def clear_broadcast_feedback(self, broadcast_id: int, user_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM broadcast_feedback WHERE broadcast_id = ? AND user_id = ?",
                (broadcast_id, user_id),
            )

    def get_broadcast_feedback_counts(self, broadcast_id: int) -> tuple[int, int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT vote, COUNT(*) AS c FROM broadcast_feedback
                WHERE broadcast_id = ?
                GROUP BY vote
                """,
                (broadcast_id,),
            ).fetchall()
        up = down = 0
        for row in rows:
            if int(row["vote"]) == 1:
                up = int(row["c"])
            elif int(row["vote"]) == -1:
                down = int(row["c"])
        return up, down

    def get_bot_stats(self) -> BotStats:
        with self._conn() as conn:
            users = conn.execute(
                "SELECT COUNT(*) AS c FROM users WHERE COALESCE(bot_blocked, 0) = 0"
            ).fetchone()["c"]
            notify = conn.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    WHERE COALESCE(bot_blocked, 0) = 0
                    UNION
                    SELECT DISTINCT s.owner_id AS id FROM subscriptions s
                    LEFT JOIN users u ON u.user_id = s.owner_id
                    WHERE COALESCE(u.bot_blocked, 0) = 0
                )
                """
            ).fetchone()["c"]
            subs_total = conn.execute(
                """
                SELECT COUNT(*) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            subs_enabled = conn.execute(
                """
                SELECT COUNT(*) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE s.enabled = 1 AND COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            unique_owners = conn.execute(
                """
                SELECT COUNT(DISTINCT s.owner_id) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            unique_twitch = conn.execute(
                """
                SELECT COUNT(DISTINCT s.twitch_user_id) AS c FROM subscriptions s
                LEFT JOIN users u ON u.user_id = s.owner_id
                WHERE COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            sys_updates = conn.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_bot_updates, 1) = 1
                  AND COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            sys_availability = conn.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_availability_updates, 1) = 1
                  AND COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            sys_other = conn.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_other_updates, 1) = 1
                  AND COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            sys_promo = conn.execute(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT user_id AS id FROM users
                    UNION
                    SELECT DISTINCT owner_id AS id FROM subscriptions
                ) AS n
                LEFT JOIN users u ON u.user_id = n.id
                WHERE COALESCE(u.receive_promo_updates, 1) = 1
                  AND COALESCE(u.bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            blocked_users = conn.execute(
                "SELECT COUNT(*) AS c FROM users WHERE bot_blocked = 1"
            ).fetchone()["c"]
            locale_en = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'en' AND COALESCE(bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            locale_ru = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'ru' AND COALESCE(bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            locale_uk = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'uk' AND COALESCE(bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            locale_it = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'it' AND COALESCE(bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            locale_es = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE locale = 'es' AND COALESCE(bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            locale_unset = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE (locale IS NULL OR locale = '')
                  AND COALESCE(bot_blocked, 0) = 0
                """
            ).fetchone()["c"]
            premium_paid = conn.execute(
                """
                SELECT COUNT(*) AS c FROM users
                WHERE COALESCE(bot_blocked, 0) = 0
                  AND (
                    COALESCE(premium_stars_until, 0)
                      > CAST(strftime('%s', 'now') AS INTEGER)
                    OR COALESCE(premium_twitch_active, 0) = 1
                    OR (
                      COALESCE(premium_features, '') NOT IN ('', '{}')
                    )
                  )
                """
            ).fetchone()["c"]
            max_users = conn.execute(
                "SELECT COUNT(*) AS c FROM max_users"
            ).fetchone()["c"]
            max_destinations_enabled = conn.execute(
                """
                SELECT COUNT(*) AS c FROM max_destinations
                WHERE COALESCE(enabled, 0) = 1
                """
            ).fetchone()["c"]
        return BotStats(
            users=int(users),
            notify_users=int(notify),
            subscriptions_total=int(subs_total),
            subscriptions_enabled=int(subs_enabled),
            subscriptions_disabled=int(subs_total) - int(subs_enabled),
            unique_owners=int(unique_owners),
            unique_twitch_channels=int(unique_twitch),
            premium_paid=int(premium_paid),
            sys_updates=int(sys_updates),
            sys_availability=int(sys_availability),
            sys_other=int(sys_other),
            sys_promo=int(sys_promo),
            blocked_users=int(blocked_users),
            locale_en=int(locale_en),
            locale_ru=int(locale_ru),
            locale_uk=int(locale_uk),
            locale_it=int(locale_it),
            locale_es=int(locale_es),
            locale_unset=int(locale_unset),
            max_users=int(max_users),
            max_destinations_enabled=int(max_destinations_enabled),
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
            conn.execute(
                """
                INSERT INTO twitch_sync (
                    owner_id, twitch_user_id, refresh_token,
                    period_days, next_sync_at, last_sync_at, needs_reauth
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    refresh_token = excluded.refresh_token,
                    period_days = excluded.period_days,
                    next_sync_at = excluded.next_sync_at,
                    last_sync_at = excluded.last_sync_at,
                    needs_reauth = 0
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
            row = conn.execute(
                "SELECT * FROM twitch_sync WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if not row:
            return None
        sync = _row_to_twitch_sync(row)
        plain = try_decrypt_secret(sync.refresh_token)
        if plain is None:
            self.set_twitch_sync_needs_reauth(owner_id, True)
            with self._conn() as conn:
                conn.execute(
                    "UPDATE twitch_sync SET refresh_token = '' WHERE owner_id = ?",
                    (owner_id,),
                )
            sync.refresh_token = ""
            sync.needs_reauth = True
            return sync
        sync.refresh_token = plain
        return sync

    def delete_twitch_sync(self, owner_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM twitch_sync WHERE owner_id = ?",
                (owner_id,),
            )
            return cur.rowcount > 0

    def set_twitch_sync_period(
        self, owner_id: int, period_days: int, next_sync_at: str
    ) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE twitch_sync
                SET period_days = ?, next_sync_at = ?
                WHERE owner_id = ?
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
            conn.execute(
                """
                UPDATE twitch_sync
                SET refresh_token = ?, last_sync_at = ?, next_sync_at = ?,
                    needs_reauth = 0
                WHERE owner_id = ?
                """,
                (enc, last_sync_at, next_sync_at, owner_id),
            )

    def get_due_twitch_syncs(self, now_iso: str) -> list[TwitchSync]:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM twitch_sync
                WHERE next_sync_at <= ?
                  AND COALESCE(needs_reauth, 0) = 0
                ORDER BY next_sync_at
                """,
                (now_iso,),
            ).fetchall()
        out: list[TwitchSync] = []
        for r in rows:
            sync = _row_to_twitch_sync(r)
            plain = try_decrypt_secret(sync.refresh_token)
            if plain is None:
                # Clear blob + flag so the next due poll does not re-decrypt.
                self.set_twitch_sync_needs_reauth(sync.owner_id, True)
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE twitch_sync SET refresh_token = '' WHERE owner_id = ?",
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
            row = conn.execute(
                """
                SELECT 1 FROM twitch_sync
                WHERE period_days > 0
                  AND COALESCE(refresh_token, '') != ''
                  AND COALESCE(needs_reauth, 0) = 0
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def set_twitch_sync_needs_reauth(self, owner_id: int, needs: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE twitch_sync
                SET needs_reauth = ?
                WHERE owner_id = ?
                """,
                (int(bool(needs)), owner_id),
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
            conn.execute(
                """
                INSERT INTO steam_sync (
                    owner_id, steam_id, period_days, next_sync_at, last_sync_at,
                    sync_giveaways, sync_releases
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    steam_id = excluded.steam_id,
                    period_days = excluded.period_days,
                    next_sync_at = excluded.next_sync_at,
                    last_sync_at = excluded.last_sync_at,
                    sync_giveaways = excluded.sync_giveaways,
                    sync_releases = excluded.sync_releases
                """,
                (
                    owner_id,
                    str(steam_id),
                    int(period_days),
                    next_sync_at,
                    last,
                    int(giveaways),
                    int(releases),
                ),
            )

    def get_steam_sync(self, owner_id: int) -> SteamSync | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM steam_sync WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        return _row_to_steam_sync(row) if row else None

    def delete_steam_sync(self, owner_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM steam_sync WHERE owner_id = ?",
                (owner_id,),
            )
            return cur.rowcount > 0

    def set_steam_sync_period(
        self, owner_id: int, period_days: int, next_sync_at: str
    ) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE steam_sync
                SET period_days = ?, next_sync_at = ?
                WHERE owner_id = ?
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
            conn.execute(
                """
                UPDATE steam_sync
                SET last_sync_at = ?, next_sync_at = ?
                WHERE owner_id = ?
                """,
                (last_sync_at, next_sync_at, owner_id),
            )

    def get_due_steam_syncs(self, now_iso: str) -> list[SteamSync]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM steam_sync
                WHERE next_sync_at <= ?
                  AND period_days > 0
                  AND (sync_giveaways = 1 OR sync_releases = 1)
                ORDER BY next_sync_at
                """,
                (now_iso,),
            ).fetchall()
        return [_row_to_steam_sync(r) for r in rows]

    def has_any_periodic_steam_sync(self) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM steam_sync
                WHERE period_days > 0
                  AND (sync_giveaways = 1 OR sync_releases = 1)
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def get_whisper_alert(self, owner_id: int) -> WhisperAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM whisper_alerts WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if not row:
            return None
        alert = _row_to_whisper_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE whisper_alerts SET refresh_token = '' WHERE owner_id = ?",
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
            rows = conn.execute(
                """
                SELECT * FROM whisper_alerts
                WHERE twitch_user_id = ? AND enabled = 1
                ORDER BY owner_id
                """,
                (twitch_user_id,),
            ).fetchall()
        out: list[WhisperAlert] = []
        for row in rows:
            alert = _row_to_whisper_alert(row)
            plain = try_decrypt_secret(alert.refresh_token)
            if plain is None:
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE whisper_alerts SET refresh_token = '' WHERE owner_id = ?",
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
            conn.execute(
                """
                INSERT INTO whisper_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token,
                    eventsub_id = excluded.eventsub_id
                """,
                (
                    owner_id,
                    1 if enabled else 0,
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
            if eventsub_id is None:
                conn.execute(
                    "UPDATE whisper_alerts SET enabled = ? WHERE owner_id = ?",
                    (1 if enabled else 0, owner_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE whisper_alerts
                    SET enabled = ?, eventsub_id = ?
                    WHERE owner_id = ?
                    """,
                    (1 if enabled else 0, eventsub_id, owner_id),
                )

    def disable_whisper_alerts_for_twitch_user(self, twitch_user_id: str) -> list[int]:
        if not twitch_user_id:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_id FROM whisper_alerts
                WHERE twitch_user_id = ? AND enabled = 1
                """,
                (twitch_user_id,),
            ).fetchall()
            conn.execute(
                """
                UPDATE whisper_alerts
                SET enabled = 0, eventsub_id = ''
                WHERE twitch_user_id = ?
                """,
                (twitch_user_id,),
            )
        return [int(r["owner_id"]) for r in rows]

    def get_collab_alert(self, owner_id: int) -> CollabAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM collab_alerts WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if not row:
            return None
        alert = _row_to_collab_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE collab_alerts SET refresh_token = '' WHERE owner_id = ?",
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
            conn.execute(
                """
                INSERT INTO collab_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id, paused_for_reauth
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token,
                    eventsub_id = excluded.eventsub_id,
                    paused_for_reauth = 0
                """,
                (
                    owner_id,
                    1 if enabled else 0,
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
            rows = conn.execute(
                """
                SELECT owner_id FROM collab_alerts
                WHERE twitch_user_id = ? AND enabled = 1
                """,
                (twitch_user_id,),
            ).fetchall()
            conn.execute(
                """
                UPDATE collab_alerts
                SET enabled = 0, eventsub_id = ''
                WHERE twitch_user_id = ?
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
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE twitch_user_id = ?
                  AND enabled = 1
                  AND COALESCE(notify_on_collab, 0) = 1
                  AND TRIM(COALESCE(collab_message_template, '')) != ''
                  AND COALESCE(delivery_paused, 0) = 0
                  AND COALESCE(trial_paused, 0) = 0
                ORDER BY id
                """,
                (twitch_user_id,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def claim_collab_guest_seen(self, session_id: str, guest_user_id: str) -> bool:
        """True if this (session, guest) was not seen before (first claim wins)."""
        sid = str(session_id or "").strip()
        gid = str(guest_user_id or "").strip()
        if not sid or not gid:
            return True
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO collab_guest_seen (session_id, guest_user_id, seen_at)
                    VALUES (?, ?, ?)
                    """,
                    (sid, gid, now),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def take_collab_paused_for_reauth(self, owner_id: int) -> CollabAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM collab_alerts
                WHERE owner_id = ? AND COALESCE(paused_for_reauth, 0) = 1
                """,
                (owner_id,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE collab_alerts SET paused_for_reauth = 0 WHERE owner_id = ?
                """,
                (owner_id,),
            )
        alert = _row_to_collab_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE collab_alerts SET refresh_token = '' WHERE owner_id = ?",
                    (owner_id,),
                )
            alert.refresh_token = ""
        else:
            alert.refresh_token = plain
        return alert

    def get_follow_monitor(self, owner_id: int) -> FollowMonitor | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM follow_monitor WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if not row:
            return None
        mon = _row_to_follow_monitor(row)
        plain = try_decrypt_secret(mon.refresh_token)
        if plain is None:
            self.set_follow_monitor_needs_reauth(owner_id, True)
            with self._conn() as conn:
                conn.execute(
                    "UPDATE follow_monitor SET refresh_token = '' WHERE owner_id = ?",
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
            existing = conn.execute(
                "SELECT baseline_done FROM follow_monitor WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            keep_baseline = (
                bool(existing["baseline_done"])
                if existing is not None and baseline_done is None
                else bool(baseline_done) if baseline_done is not None else False
            )
            conn.execute(
                """
                INSERT INTO follow_monitor (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, next_sync_at, last_sync_at,
                    needs_reauth, baseline_done
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token,
                    next_sync_at = COALESCE(excluded.next_sync_at, follow_monitor.next_sync_at),
                    last_sync_at = COALESCE(excluded.last_sync_at, follow_monitor.last_sync_at),
                    needs_reauth = excluded.needs_reauth,
                    baseline_done = excluded.baseline_done
                """,
                (
                    owner_id,
                    1 if enabled else 0,
                    twitch_user_id,
                    twitch_login,
                    enc,
                    next_sync_at,
                    last_sync_at,
                    1 if needs_reauth else 0,
                    1 if keep_baseline else 0,
                ),
            )

    def set_follow_monitor_enabled(self, owner_id: int, enabled: bool) -> None:
        with self._conn() as conn:
            if enabled:
                conn.execute(
                    """
                    UPDATE follow_monitor
                    SET enabled = 1,
                        next_sync_at = COALESCE(next_sync_at, ?)
                    WHERE owner_id = ?
                    """,
                    (datetime.now(timezone.utc).isoformat(), owner_id),
                )
            else:
                # Preserve notify_* — premium-beta-pause: settings stay, runtime pauses.
                conn.execute(
                    """
                    UPDATE follow_monitor
                    SET enabled = 0
                    WHERE owner_id = ?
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
            if notify_follow is not None:
                conn.execute(
                    "UPDATE follow_monitor SET notify_follow = ? WHERE owner_id = ?",
                    (1 if notify_follow else 0, owner_id),
                )
            if notify_unfollow is not None:
                conn.execute(
                    "UPDATE follow_monitor SET notify_unfollow = ? WHERE owner_id = ?",
                    (1 if notify_unfollow else 0, owner_id),
                )
            if notify_live is not None:
                conn.execute(
                    "UPDATE follow_monitor SET notify_live = ? WHERE owner_id = ?",
                    (1 if notify_live else 0, owner_id),
                )

    def set_follow_monitor_eventsub_id(self, owner_id: int, eventsub_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE follow_monitor SET eventsub_id = ? WHERE owner_id = ?",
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
                conn.execute(
                    "UPDATE follow_monitor SET refresh_token = '' WHERE owner_id = ?",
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
            row = conn.execute(
                "SELECT * FROM follow_monitor WHERE eventsub_id = ?",
                (eid,),
            ).fetchone()
        return self._follow_monitor_from_row(row)

    def list_follow_monitors_live_eventsub(self) -> list[FollowMonitor]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM follow_monitor
                WHERE enabled = 1
                  AND COALESCE(notify_live, 0) = 1
                  AND COALESCE(needs_reauth, 0) = 0
                """
            ).fetchall()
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
            if refresh_token is not None:
                enc = encrypt_secret(refresh_token) if refresh_token else ""
                conn.execute(
                    """
                    UPDATE follow_monitor
                    SET last_sync_at = ?, next_sync_at = ?, refresh_token = ?,
                        baseline_done = ?, needs_reauth = ?
                    WHERE owner_id = ?
                    """,
                    (
                        last_sync_at,
                        next_sync_at,
                        enc,
                        1 if baseline_done else 0,
                        1 if needs_reauth else 0,
                        owner_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE follow_monitor
                    SET last_sync_at = ?, next_sync_at = ?,
                        baseline_done = ?, needs_reauth = ?
                    WHERE owner_id = ?
                    """,
                    (
                        last_sync_at,
                        next_sync_at,
                        1 if baseline_done else 0,
                        1 if needs_reauth else 0,
                        owner_id,
                    ),
                )

    def set_follow_monitor_needs_reauth(self, owner_id: int, needs: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE follow_monitor SET needs_reauth = ? WHERE owner_id = ?",
                (1 if needs else 0, owner_id),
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
            conn.execute(
                """
                INSERT INTO twitch_sync (
                    owner_id, twitch_user_id, refresh_token,
                    period_days, next_sync_at, last_sync_at, needs_reauth
                ) VALUES (?, ?, ?, 0, ?, NULL, 0)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    refresh_token = excluded.refresh_token,
                    needs_reauth = 0
                """,
                (owner_id, twitch_user_id, enc, now),
            )
            conn.execute(
                """
                INSERT INTO follow_monitor (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, needs_reauth
                ) VALUES (?, 0, ?, ?, ?, 0)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token,
                    needs_reauth = 0
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            conn.execute(
                """
                INSERT INTO whisper_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id, paused_for_reauth
                ) VALUES (?, 0, ?, ?, ?, '', 0)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            conn.execute(
                """
                INSERT INTO collab_alerts (
                    owner_id, enabled, twitch_user_id, twitch_login,
                    refresh_token, eventsub_id, paused_for_reauth
                ) VALUES (?, 0, ?, ?, ?, '', 0)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            conn.execute(
                """
                INSERT INTO chat_auth (
                    owner_id, twitch_user_id, twitch_login, refresh_token
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )
            conn.execute(
                """
                UPDATE users SET
                    premium_twitch_refresh = ?,
                    premium_twitch_needs_reauth = 0
                WHERE user_id = ?
                """,
                (enc, owner_id),
            )
            # Keep twitch_user_id on premium row if empty.
            conn.execute(
                """
                UPDATE users
                SET premium_twitch_user_id = ?
                WHERE user_id = ?
                  AND COALESCE(premium_twitch_user_id, '') = ''
                """,
                (twitch_user_id, owner_id),
            )
            conn.execute(
                """
                UPDATE users SET twitch_reauth_notified_at = NULL WHERE user_id = ?
                """,
                (owner_id,),
            )

    def revoke_user_twitch_oauth_tokens(self, owner_id: int) -> None:
        """Clear Twitch OAuth secrets; keep feature settings + follow history.

        Caller should run ``pause_for_twitch_reauth`` so sync-subs / whispers
        can be restored after the next fan-out.
        """
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE twitch_sync
                SET refresh_token = '', needs_reauth = 1
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            # Keep enabled / notify_* / baseline / events / followers.
            conn.execute(
                """
                UPDATE follow_monitor
                SET refresh_token = '', needs_reauth = 1, eventsub_id = ''
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            conn.execute(
                """
                UPDATE whisper_alerts
                SET refresh_token = '', eventsub_id = ''
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            conn.execute(
                """
                UPDATE collab_alerts
                SET refresh_token = '', eventsub_id = ''
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            conn.execute(
                """
                UPDATE chat_auth
                SET refresh_token = ''
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            conn.execute(
                """
                UPDATE drops_auth
                SET refresh_token = '', access_token = '', access_expires_at = 0
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            conn.execute(
                """
                UPDATE users
                SET premium_twitch_refresh = '',
                    premium_twitch_needs_reauth = 0,
                    twitch_reauth_notified_at = NULL
                WHERE user_id = ?
                """,
                (owner_id,),
            )

    def revoke_user_donationalerts_oauth_tokens(self, owner_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM donationalerts_auth WHERE owner_id = ?", (owner_id,)
            )

    def revoke_user_oauth_tokens(self, owner_id: int) -> None:
        self.revoke_user_twitch_oauth_tokens(owner_id)
        self.revoke_user_donationalerts_oauth_tokens(owner_id)

    def list_owners_needing_twitch_reauth(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_id AS uid FROM twitch_sync
                WHERE COALESCE(needs_reauth, 0) = 1
                UNION
                SELECT owner_id AS uid FROM follow_monitor
                WHERE COALESCE(needs_reauth, 0) = 1
                UNION
                SELECT user_id AS uid FROM users
                WHERE COALESCE(premium_twitch_needs_reauth, 0) = 1
                """
            ).fetchall()
        return sorted({int(r["uid"]) for r in rows})

    def mark_twitch_stores_needs_reauth(self, owner_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE twitch_sync SET needs_reauth = 1 WHERE owner_id = ?",
                (owner_id,),
            )
            conn.execute(
                "UPDATE follow_monitor SET needs_reauth = 1 WHERE owner_id = ?",
                (owner_id,),
            )
            conn.execute(
                """
                UPDATE users SET premium_twitch_needs_reauth = 1
                WHERE user_id = ?
                """,
                (owner_id,),
            )

    def pause_for_twitch_reauth(self, owner_id: int) -> tuple[int, bool]:
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE subscriptions
                SET enabled = 0, paused_for_reauth = 1
                WHERE owner_id = ?
                  AND from_twitch_sync = 1
                  AND enabled = 1
                """,
                (owner_id,),
            )
            subs = int(cur.rowcount)
            row = conn.execute(
                """
                SELECT enabled FROM whisper_alerts WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()
            whisper_paused = False
            if row and bool(row["enabled"]):
                conn.execute(
                    """
                    UPDATE whisper_alerts
                    SET enabled = 0, eventsub_id = '', paused_for_reauth = 1
                    WHERE owner_id = ?
                    """,
                    (owner_id,),
                )
                whisper_paused = True
            crow = conn.execute(
                """
                SELECT enabled FROM collab_alerts WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()
            if crow and bool(crow["enabled"]):
                conn.execute(
                    """
                    UPDATE collab_alerts
                    SET enabled = 0, eventsub_id = '', paused_for_reauth = 1
                    WHERE owner_id = ?
                    """,
                    (owner_id,),
                )
        return subs, whisper_paused

    def list_subscriptions_paused_for_reauth(self, owner_id: int) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE owner_id = ? AND COALESCE(paused_for_reauth, 0) = 1
                ORDER BY id
                """,
                (owner_id,),
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def clear_subscription_paused_for_reauth(
        self, sub_id: int, owner_id: int, *, enabled: bool
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE subscriptions
                SET paused_for_reauth = 0, enabled = ?
                WHERE id = ? AND owner_id = ?
                """,
                (1 if enabled else 0, sub_id, owner_id),
            )

    def take_whisper_paused_for_reauth(self, owner_id: int) -> WhisperAlert | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM whisper_alerts
                WHERE owner_id = ? AND COALESCE(paused_for_reauth, 0) = 1
                """,
                (owner_id,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE whisper_alerts SET paused_for_reauth = 0 WHERE owner_id = ?
                """,
                (owner_id,),
            )
        alert = _row_to_whisper_alert(row)
        plain = try_decrypt_secret(alert.refresh_token)
        if plain is None:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE whisper_alerts SET refresh_token = '' WHERE owner_id = ?",
                    (owner_id,),
                )
            alert.refresh_token = ""
        else:
            alert.refresh_token = plain
        return alert

    def get_twitch_reauth_notified_at(self, owner_id: int) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT twitch_reauth_notified_at FROM users WHERE user_id = ?",
                (owner_id,),
            ).fetchone()
        if not row:
            return None
        val = row["twitch_reauth_notified_at"] if "twitch_reauth_notified_at" in row.keys() else None
        return str(val) if val else None

    def set_twitch_reauth_notified_at(
        self, owner_id: int, notified_at: str | None
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    twitch_reauth_notified_at = ?
                WHERE user_id = ?
                """,
                (notified_at, owner_id),
            )

    def get_due_follow_monitors(self, now_iso: str) -> list[FollowMonitor]:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM follow_monitor
                WHERE enabled = 1
                  AND COALESCE(needs_reauth, 0) = 0
                  AND next_sync_at IS NOT NULL
                  AND next_sync_at <= ?
                ORDER BY next_sync_at
                """,
                (now_iso,),
            ).fetchall()
        out: list[FollowMonitor] = []
        for row in rows:
            mon = _row_to_follow_monitor(row)
            plain = try_decrypt_secret(mon.refresh_token)
            if plain is None:
                self.set_follow_monitor_needs_reauth(mon.owner_id, True)
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE follow_monitor SET refresh_token = '' WHERE owner_id = ?",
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
            row = conn.execute(
                """
                SELECT 1 FROM follow_monitor
                WHERE enabled = 1 AND COALESCE(needs_reauth, 0) = 0
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def get_channel_stats_track(self, owner_id: int) -> ChannelStatsTrack | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM channel_stats_track WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO channel_stats_track (
                    owner_id, enabled, twitch_user_id, twitch_login, display_name,
                    linked_at, last_sample_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    display_name = excluded.display_name,
                    linked_at = COALESCE(excluded.linked_at, channel_stats_track.linked_at),
                    last_sample_at = COALESCE(
                        excluded.last_sample_at, channel_stats_track.last_sample_at
                    )
                """,
                (
                    owner_id,
                    1 if enabled else 0,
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
            conn.execute(
                "UPDATE channel_stats_track SET enabled = ? WHERE owner_id = ?",
                (1 if enabled else 0, owner_id),
            )
            conn.commit()

    def list_enabled_channel_stats_tracks(self) -> list[ChannelStatsTrack]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM channel_stats_track
                WHERE enabled = 1 AND twitch_user_id != ''
                """
            ).fetchall()
        return [_row_to_channel_stats_track(r) for r in rows]

    def has_any_enabled_channel_stats(self) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM channel_stats_track
                WHERE enabled = 1 AND twitch_user_id != ''
                LIMIT 1
                """
            ).fetchone()
        return row is not None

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
            conn.execute(
                """
                INSERT INTO channel_stats_samples (
                    owner_id, sampled_at, viewer_count, game_id, game_name, stream_id
                ) VALUES (?, ?, ?, ?, ?, ?)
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
            conn.execute(
                """
                UPDATE channel_stats_track
                SET last_sample_at = ?
                WHERE owner_id = ?
                """,
                (sampled_at, owner_id),
            )
            conn.commit()

    def list_channel_stats_samples(
        self, owner_id: int, *, since_iso: str | None = None
    ) -> list[ChannelStatsSample]:
        with self._conn() as conn:
            if since_iso:
                rows = conn.execute(
                    """
                    SELECT * FROM channel_stats_samples
                    WHERE owner_id = ? AND sampled_at >= ?
                    ORDER BY sampled_at ASC
                    """,
                    (owner_id, since_iso),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM channel_stats_samples
                    WHERE owner_id = ?
                    ORDER BY sampled_at ASC
                    """,
                    (owner_id,),
                ).fetchall()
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
            conn.execute(
                """
                INSERT INTO max_users (max_user_id, username, lang, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(max_user_id) DO UPDATE SET
                    username = CASE
                        WHEN excluded.username != '' THEN excluded.username
                        ELSE max_users.username
                    END,
                    lang = CASE
                        WHEN excluded.lang != '' THEN excluded.lang
                        ELSE max_users.lang
                    END
                """,
                (int(max_user_id), username or "", lang or "", now),
            )
            row = conn.execute(
                "SELECT * FROM max_users WHERE max_user_id = ?",
                (int(max_user_id),),
            ).fetchone()
        assert row is not None
        return _row_to_max_user(row)

    def get_max_user(self, max_user_id: int) -> MaxUser | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM max_users WHERE max_user_id = ?",
                (int(max_user_id),),
            ).fetchone()
        return _row_to_max_user(row) if row else None

    def get_max_dm_destination(self, max_user_id: int) -> MaxDestination | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM max_destinations
                WHERE max_user_id = ? AND kind = 'dm'
                ORDER BY id ASC
                LIMIT 1
                """,
                (int(max_user_id),),
            ).fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_destination_by_public_id(self, public_id: str) -> MaxDestination | None:
        pid = (public_id or "").strip()
        if not pid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM max_destinations WHERE public_id = ?",
                (pid,),
            ).fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_destination_by_id(self, dest_id: int) -> MaxDestination | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM max_destinations WHERE id = ?",
                (int(dest_id),),
            ).fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_destination_by_chat_id(self, chat_id: int) -> MaxDestination | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM max_destinations
                WHERE chat_id = ? AND kind IN ('chat', 'channel')
                ORDER BY id ASC
                LIMIT 1
                """,
                (int(chat_id),),
            ).fetchone()
        return _row_to_max_destination(row) if row else None

    def get_max_official_channel_chat_id(self) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT chat_id FROM max_official_channel WHERE singleton = 1"
            ).fetchone()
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
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO max_official_channel (singleton, chat_id, link, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(singleton) DO UPDATE SET
                    chat_id = excluded.chat_id,
                    link = excluded.link,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), (link or "").strip(), now),
            )
            conn.commit()

    def list_max_destinations(
        self, max_user_id: int, *, enabled_only: bool = False
    ) -> list[MaxDestination]:
        sql = "SELECT * FROM max_destinations WHERE max_user_id = ?"
        params: list[object] = [int(max_user_id)]
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY kind ASC, id ASC"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_max_destination(r) for r in rows]

    def set_max_destination_enabled(self, dest_id: int, enabled: bool) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE max_destinations SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, int(dest_id)),
            )
            conn.commit()
            return int(cur.rowcount or 0) > 0

    def consume_max_link_code(self, code: str, *, consumed_at: str | None = None) -> bool:
        raw = (code or "").strip()
        if not raw:
            return False
        now = consumed_at or datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE max_link_codes
                SET consumed_at = ?
                WHERE code = ? AND consumed_at IS NULL
                """,
                (now, raw),
            )
            conn.commit()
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
            cur = conn.execute(
                """
                INSERT INTO max_destinations (
                    max_user_id, kind, chat_id, public_id, webhook_secret, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(max_user_id),
                    kind or "dm",
                    chat_id,
                    public_id,
                    webhook_secret,
                    1 if enabled else 0,
                    now,
                ),
            )
            dest_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM max_destinations WHERE id = ?",
                (dest_id,),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO max_link_codes (code, max_user_id, dest_id, expires_at, consumed_at)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (code, int(max_user_id), int(dest_id), expires_at),
            )
            row = conn.execute(
                "SELECT * FROM max_link_codes WHERE code = ?",
                (code,),
            ).fetchone()
        assert row is not None
        return _row_to_max_link_code(row)

    def get_max_link_code(self, code: str) -> MaxLinkCode | None:
        raw = (code or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM max_link_codes WHERE code = ?",
                (raw,),
            ).fetchone()
        return _row_to_max_link_code(row) if row else None

    def mark_max_delivery_seen(self, delivery_id: str, dest_id: int) -> bool:
        """Return True if newly recorded; False if already seen."""
        did = (delivery_id or "").strip()
        if not did:
            return False
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO max_delivery_log (delivery_id, dest_id, received_at)
                    VALUES (?, ?, ?)
                    """,
                    (did, int(dest_id), now),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def unmark_max_delivery_seen(self, delivery_id: str, dest_id: int) -> None:
        """Release a claimed delivery after its send failed."""
        did = (delivery_id or "").strip()
        if not did:
            return
        with self._conn() as conn:
            conn.execute(
                """
                DELETE FROM max_delivery_log
                WHERE delivery_id = ? AND dest_id = ?
                """,
                (did, int(dest_id)),
            )
            conn.commit()

    def has_max_delivery(self, delivery_id: str) -> bool:
        did = (delivery_id or "").strip()
        if not did:
            return False
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM max_delivery_log WHERE delivery_id = ?",
                (did,),
            ).fetchone()
        return row is not None

    def prune_channel_stats_samples(self, before_iso: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM channel_stats_samples WHERE sampled_at < ?",
                (before_iso,),
            )
            conn.commit()
            return int(cur.rowcount or 0)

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
            conn.execute(
                """
                INSERT INTO stream_category_marks (
                    twitch_user_id, login, stream_id, kind,
                    game_id, game_name, prev_game_name, marked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
            rows = conn.execute(
                """
                SELECT * FROM stream_category_marks
                WHERE stream_id = ?
                ORDER BY marked_at ASC, id ASC
                """,
                (stream_id,),
            ).fetchall()
        return [_row_to_stream_category_mark(r) for r in rows]

    def prune_stream_category_marks(self, before_iso: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM stream_category_marks WHERE marked_at < ?",
                (before_iso,),
            )
            conn.commit()
            return int(cur.rowcount or 0)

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
            conn.execute(
                "DELETE FROM vod_proxy_links WHERE user_id = ? AND expires_at <= ?",
                (int(user_id), int(created_at)),
            )
            conn.execute(
                """
                INSERT INTO vod_proxy_links (
                    user_id, vod_id, title, token, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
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
            conn.execute(
                "DELETE FROM vod_proxy_links WHERE user_id = ? AND expires_at <= ?",
                (int(user_id), int(now)),
            )
            conn.commit()
            rows = conn.execute(
                """
                SELECT * FROM vod_proxy_links
                WHERE user_id = ? AND expires_at > ?
                ORDER BY created_at DESC, id DESC
                """,
                (int(user_id), int(now)),
            ).fetchall()
        return [_row_to_vod_proxy_link(r) for r in rows]

    def list_follow_monitor_followers(
        self, owner_id: int, *, limit: int = 5000, offset: int = 0
    ) -> list[FollowMonitorFollower]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM follow_monitor_followers
                WHERE owner_id = ?
                ORDER BY LOWER(login)
                LIMIT ? OFFSET ?
                """,
                (owner_id, max(1, limit), max(0, offset)),
            ).fetchall()
        return [_row_to_follow_monitor_follower(r) for r in rows]

    def count_follow_monitor_followers(self, owner_id: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM follow_monitor_followers WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        return int(row["c"] if row else 0)

    def follow_monitor_has_follower(self, owner_id: int, twitch_user_id: str) -> bool:
        tid = (twitch_user_id or "").strip()
        if not tid:
            return False
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM follow_monitor_followers
                WHERE owner_id = ? AND twitch_user_id = ?
                LIMIT 1
                """,
                (owner_id, tid),
            ).fetchone()
        return row is not None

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
            cur = conn.execute(
                """
                INSERT INTO follow_monitor_followers (
                    owner_id, twitch_user_id, login, display_name, followed_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, twitch_user_id) DO NOTHING
                """,
                (owner_id, tid, login or "", display_name or "", followed_at or ""),
            )
            return int(cur.rowcount or 0) > 0

    def replace_follow_monitor_followers(
        self,
        owner_id: int,
        followers: list[tuple[str, str, str, str]],
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM follow_monitor_followers WHERE owner_id = ?",
                (owner_id,),
            )
            if followers:
                conn.executemany(
                    """
                    INSERT INTO follow_monitor_followers (
                        owner_id, twitch_user_id, login, display_name, followed_at
                    ) VALUES (?, ?, ?, ?, ?)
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
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if since:
            clauses.append("detected_at >= ?")
            params.append(since)
        where = " AND ".join(clauses)
        params.extend([max(1, limit), max(0, offset)])
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM follow_monitor_events
                WHERE {where}
                ORDER BY detected_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
        return [_row_to_follow_monitor_event(r) for r in rows]

    def count_follow_monitor_events(
        self,
        owner_id: int,
        *,
        event_type: str | None = None,
        since: str | None = None,
    ) -> int:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if since:
            clauses.append("detected_at >= ?")
            params.append(since)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS c FROM follow_monitor_events
                WHERE {where}
                """,
                params,
            ).fetchone()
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
            conn.executemany(
                """
                INSERT INTO follow_monitor_events (
                    owner_id, event_type, twitch_user_id, login,
                    display_name, detected_at
                ) VALUES (?, ?, ?, ?, ?, ?)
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
            cur = conn.execute(
                """
                SELECT 'current' AS source, twitch_user_id, login, display_name,
                       followed_at AS at
                FROM follow_monitor_followers
                WHERE owner_id = ?
                  AND (LOWER(login) LIKE ? OR LOWER(display_name) LIKE ?)
                UNION ALL
                SELECT event_type AS source, twitch_user_id, login, display_name,
                       detected_at AS at
                FROM follow_monitor_events
                WHERE owner_id = ?
                  AND (LOWER(login) LIKE ? OR LOWER(display_name) LIKE ?)
                ORDER BY at DESC
                LIMIT ?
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
            row = conn.execute(
                "SELECT * FROM chat_auth WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if not row:
            return None
        auth = _row_to_chat_auth(row)
        plain = try_decrypt_secret(auth.refresh_token)
        if plain is None:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE chat_auth SET refresh_token = '' WHERE owner_id = ?",
                    (owner_id,),
                )
            auth.refresh_token = ""
        else:
            auth.refresh_token = plain
        return auth

    def get_audio_watch(self, owner_id: int) -> AudioWatch | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM audio_watch WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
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
            row = conn.execute(
                "SELECT * FROM audio_watch WHERE pair_hash = ?",
                (pair_hash,),
            ).fetchone()
        if not row:
            return None
        return _row_to_audio_watch(row)

    def ensure_audio_watch(self, owner_id: int) -> AudioWatch:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO audio_watch (owner_id) VALUES (?)
                ON CONFLICT(owner_id) DO NOTHING
                """,
                (owner_id,),
            )
        watch = self.get_audio_watch(owner_id)
        assert watch is not None
        return watch

    def set_audio_watch_enabled(self, owner_id: int, enabled: bool) -> None:
        self.ensure_audio_watch(owner_id)
        with self._conn() as conn:
            conn.execute(
                "UPDATE audio_watch SET enabled = ? WHERE owner_id = ?",
                (1 if enabled else 0, owner_id),
            )

    def set_audio_watch_dest(self, owner_id: int, dest: str) -> None:
        self.ensure_audio_watch(owner_id)
        value = dest if dest in ("telegram", "chat") else "telegram"
        with self._conn() as conn:
            conn.execute(
                "UPDATE audio_watch SET dest = ? WHERE owner_id = ?",
                (value, owner_id),
            )

    def set_audio_watch_pair(
        self, owner_id: int, *, pair_hash: str, pair_token: str
    ) -> None:
        from token_crypto import encrypt_secret

        self.ensure_audio_watch(owner_id)
        enc = encrypt_secret(pair_token) if pair_token else ""
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE audio_watch
                SET pair_hash = ?, pair_token = ?
                WHERE owner_id = ?
                """,
                (pair_hash, enc, owner_id),
            )

    def touch_audio_watch_agent(
        self, owner_id: int, *, seen_at: int, status: str
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE audio_watch
                SET last_seen_at = ?, agent_status = ?
                WHERE owner_id = ?
                """,
                (int(seen_at), str(status or "")[:64], owner_id),
            )

    def set_audio_watch_problem(self, owner_id: int, problem: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE audio_watch SET last_problem = ? WHERE owner_id = ?",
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
            conn.execute(
                "UPDATE audio_watch SET alert_message_ids = ? WHERE owner_id = ?",
                (json.dumps(clean), owner_id),
            )

    def delete_whisper_alert(self, owner_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM whisper_alerts WHERE owner_id = ?", (owner_id,))

    def delete_chat_auth(self, owner_id: int) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM chat_auth WHERE owner_id = ?", (owner_id,))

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
            conn.execute(
                """
                INSERT INTO chat_auth (
                    owner_id, twitch_user_id, twitch_login, refresh_token
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token
                """,
                (owner_id, twitch_user_id, twitch_login, enc),
            )

    def get_drops_auth(self, owner_id: int) -> DropsAuth | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM drops_auth WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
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
                conn.execute(
                    """
                    UPDATE drops_auth
                    SET refresh_token = '', access_token = '', access_expires_at = 0
                    WHERE owner_id = ?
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
            conn.execute(
                """
                INSERT INTO drops_auth (
                    owner_id, twitch_user_id, twitch_login, refresh_token,
                    access_token, access_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    twitch_user_id = excluded.twitch_user_id,
                    twitch_login = excluded.twitch_login,
                    refresh_token = excluded.refresh_token,
                    access_token = excluded.access_token,
                    access_expires_at = excluded.access_expires_at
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
            conn.execute(
                """
                UPDATE drops_auth SET digest_enabled = ? WHERE owner_id = ?
                """,
                (int(bool(enabled)), owner_id),
            )

    def list_drops_digest_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_id FROM drops_auth
                WHERE digest_enabled = 1
                """
            ).fetchall()
        return [int(r["owner_id"]) for r in rows]

    def has_any_drops_work(self) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 WHERE EXISTS (
                    SELECT 1 FROM drops_auth WHERE digest_enabled = 1
                ) OR EXISTS (
                    SELECT 1 FROM subscriptions
                    WHERE enabled = 1
                      AND COALESCE(notify_on_drops, 0) = 1
                      AND COALESCE(drops_game_id, '') != ''
                )
                """
            ).fetchone()
        return row is not None

    def update_drops_auth_refresh(self, owner_id: int, refresh_token: str) -> None:
        from token_crypto import encrypt_secret

        enc = encrypt_secret(refresh_token) if refresh_token else ""
        with self._conn() as conn:
            conn.execute(
                "UPDATE drops_auth SET refresh_token = ? WHERE owner_id = ?",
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
            if refresh_token is not None:
                enc_rt = encrypt_secret(refresh_token) if refresh_token else ""
                conn.execute(
                    """
                    UPDATE drops_auth
                    SET access_token = ?, access_expires_at = ?, refresh_token = ?
                    WHERE owner_id = ?
                    """,
                    (enc_at, int(access_expires_at or 0), enc_rt, owner_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE drops_auth
                    SET access_token = ?, access_expires_at = ?
                    WHERE owner_id = ?
                    """,
                    (enc_at, int(access_expires_at or 0), owner_id),
                )

    def delete_drops_auth(self, owner_id: int) -> None:
        # Keep the row so digest_enabled survives re-link / token wipe.
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE drops_auth
                SET refresh_token = '', access_token = '', access_expires_at = 0
                WHERE owner_id = ?
                """,
                (owner_id,),
            )

    @staticmethod
    def _row_to_giveaways_prefs(row: Any) -> GiveawaysPrefs:
        import json as _json

        stores: list[str] = []
        platforms: list[str] = []
        try:
            raw_s = _json.loads(str(row["stores_json"] or "[]"))
            if isinstance(raw_s, list):
                stores = [str(x) for x in raw_s if str(x)]
        except Exception:
            stores = []
        try:
            raw_p = _json.loads(str(row["platforms_json"] or "[]"))
            if isinstance(raw_p, list):
                platforms = [str(x) for x in raw_p if str(x)]
        except Exception:
            platforms = []
        keys = row.keys() if hasattr(row, "keys") else []
        cut_raw = row["deal_cut_min"] if "deal_cut_min" in keys else None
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
            row = conn.execute(
                "SELECT * FROM giveaways_prefs WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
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
        import json as _json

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
        stores_json = _json.dumps(list(stores), ensure_ascii=False)
        platforms_json = _json.dumps(list(platforms), ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO giveaways_prefs (
                    owner_id, stores_json, platforms_json,
                    digest_enabled, first_digest_sent, last_digest_at,
                    deal_cut_min
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    stores_json = excluded.stores_json,
                    platforms_json = excluded.platforms_json,
                    digest_enabled = excluded.digest_enabled,
                    first_digest_sent = excluded.first_digest_sent,
                    last_digest_at = excluded.last_digest_at,
                    deal_cut_min = excluded.deal_cut_min
                """,
                (
                    owner_id,
                    stores_json,
                    platforms_json,
                    int(en),
                    int(first),
                    last,
                    cut,
                ),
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
            conn.execute(
                """
                INSERT INTO giveaways_prefs (owner_id, digest_enabled)
                VALUES (?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET digest_enabled = excluded.digest_enabled
                """,
                (owner_id, int(bool(enabled))),
            )

    def list_giveaways_digest_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_id FROM giveaways_prefs
                WHERE digest_enabled = 1
                  AND stores_json != '[]'
                  AND platforms_json != '[]'
                """
            ).fetchall()
        return [int(r["owner_id"]) for r in rows]

    def has_any_giveaways_work(self) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM giveaways_prefs
                WHERE stores_json != '[]'
                  AND platforms_json != '[]'
                LIMIT 1
                """
            ).fetchone()
            if row is not None:
                return True
            row = conn.execute(
                """
                SELECT 1 FROM subscriptions
                WHERE enabled = 1
                  AND COALESCE(giveaway_watch_prefs, '') != ''
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def get_faceit_prefs(self, owner_id: int):
        from db.models import FaceitPrefs

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM faceit_prefs WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            notified = json.loads(row["notified_ids_json"] or "[]")
        except Exception:
            notified = []
        if not isinstance(notified, list):
            notified = []
        return FaceitPrefs(
            owner_id=int(row["owner_id"]),
            game=str(row["game"] or "cs2"),
            digest_enabled=bool(row["digest_enabled"]),
            notified_ids=[str(x) for x in notified],
            last_digest_at=int(row["last_digest_at"] or 0),
        )

    def upsert_faceit_prefs(
        self,
        owner_id: int,
        *,
        game: str | None = None,
        digest_enabled: bool | None = None,
        notified_ids: list[str] | None = None,
        last_digest_at: int | None = None,
    ):
        from db.models import FaceitPrefs

        cur = self.get_faceit_prefs(owner_id) or FaceitPrefs(owner_id=owner_id)
        if game is not None:
            cur.game = (game or "cs2").strip().lower() or "cs2"
        if digest_enabled is not None:
            cur.digest_enabled = bool(digest_enabled)
        if notified_ids is not None:
            cur.notified_ids = [str(x) for x in notified_ids]
        if last_digest_at is not None:
            cur.last_digest_at = int(last_digest_at)
        payload = json.dumps(cur.notified_ids or [], ensure_ascii=False)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO faceit_prefs (
                    owner_id, game, digest_enabled, notified_ids_json, last_digest_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    game = excluded.game,
                    digest_enabled = excluded.digest_enabled,
                    notified_ids_json = excluded.notified_ids_json,
                    last_digest_at = excluded.last_digest_at
                """,
                (
                    owner_id,
                    cur.game,
                    int(bool(cur.digest_enabled)),
                    payload,
                    int(cur.last_digest_at or 0),
                ),
            )
        return cur

    def list_faceit_digest_owner_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_id FROM faceit_prefs
                WHERE digest_enabled = 1
                """
            ).fetchall()
        return [int(r["owner_id"]) for r in rows]

    def has_any_faceit_work(self) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM faceit_prefs WHERE digest_enabled = 1 LIMIT 1
                """
            ).fetchone()
            if row is not None:
                return True
            row = conn.execute(
                """
                SELECT 1 FROM subscriptions
                WHERE enabled = 1
                  AND COALESCE(faceit_player_id, '') != ''
                  AND (
                    COALESCE(notify_faceit_match_ready, 0) = 1
                    OR COALESCE(notify_faceit_match_finished, 0) = 1
                  )
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def has_seen_giveaway(
        self, owner_id: int, source: str, external_id: str
    ) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM giveaway_seen
                WHERE owner_id = ? AND source = ? AND external_id = ?
                """,
                (owner_id, source, external_id),
            ).fetchone()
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
            conn.execute(
                """
                INSERT OR IGNORE INTO giveaway_seen (
                    owner_id, source, external_id, seen_at
                ) VALUES (?, ?, ?, ?)
                """,
                (owner_id, source, external_id, int(seen_at)),
            )

    def set_giveaways_last_digest(
        self, owner_id: int, entries: list[GiveawayCatalogEntry]
    ) -> None:
        payload = giveaway_entries_to_json(entries)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO giveaways_prefs (owner_id, last_digest_json)
                VALUES (?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    last_digest_json = excluded.last_digest_json
                """,
                (owner_id, payload),
            )

    def get_giveaways_last_digest(
        self, owner_id: int
    ) -> list[GiveawayCatalogEntry]:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT last_digest_json FROM giveaways_prefs
                WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()
        if not row:
            return []
        keys = row.keys() if hasattr(row, "keys") else []
        raw = row["last_digest_json"] if "last_digest_json" in keys else "[]"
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
        with self._conn() as conn:
            conn.execute("DELETE FROM giveaways_catalog")
            for e in entries:
                conn.execute(
                    """
                    INSERT INTO giveaways_catalog (
                        source, external_id, title, store_id, platforms_json,
                        claim_url, start_at, end_at, description, image_url,
                        dedupe_key, igdb_id, name, year, publisher, developer,
                        summary, cover_url, refreshed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            rows = conn.execute(
                """
                SELECT * FROM giveaways_catalog
                ORDER BY start_at DESC, title ASC
                """
            ).fetchall()
        return [self._row_to_giveaways_catalog(r) for r in rows]

    def giveaways_catalog_refreshed_at(self) -> int:
        # Negative refreshed_at = snapshot time, IGDB not enriched yet (lazy pages).
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MAX(ABS(refreshed_at)) AS ts FROM giveaways_catalog"
            ).fetchone()
        if not row or row["ts"] is None:
            return 0
        return int(row["ts"] or 0)

    def get_donationalerts_auth(self, owner_id: int) -> DonationAlertsAuth | None:
        from token_crypto import try_decrypt_secret

        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM donationalerts_auth WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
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
                conn.execute(
                    """
                    UPDATE donationalerts_auth
                    SET refresh_token = '', access_token = '', access_expires_at = 0
                    WHERE owner_id = ?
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
            conn.execute(
                """
                INSERT INTO donationalerts_auth (
                    owner_id, da_user_id, da_code, refresh_token,
                    access_token, access_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    da_user_id = excluded.da_user_id,
                    da_code = excluded.da_code,
                    refresh_token = excluded.refresh_token,
                    access_token = excluded.access_token,
                    access_expires_at = excluded.access_expires_at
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
            updates.append("refresh_token = ?")
            values.append(encrypt_secret(refresh_token) if refresh_token else "")
        if access_token is not None:
            updates.append("access_token = ?")
            values.append(encrypt_secret(access_token) if access_token else "")
        if access_expires_at is not None:
            updates.append("access_expires_at = ?")
            values.append(int(access_expires_at or 0))
        if not updates:
            return
        values.append(owner_id)
        with self._conn() as conn:
            conn.execute(
                f"UPDATE donationalerts_auth SET {', '.join(updates)} "
                "WHERE owner_id = ?",
                values,
            )

    def delete_donationalerts_auth(self, owner_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM donationalerts_auth WHERE owner_id = ?",
                (owner_id,),
            )

    def has_seen_drop_campaign(
        self, owner_id: int, campaign_id: str, subscription_id: int
    ) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM drop_campaign_seen
                WHERE owner_id = ? AND campaign_id = ? AND subscription_id = ?
                """,
                (owner_id, campaign_id, subscription_id),
            ).fetchone()
        return row is not None

    def mark_drop_campaign_seen(
        self,
        owner_id: int,
        campaign_id: str,
        subscription_id: int,
        *,
        first_seen_at: str,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO drop_campaign_seen (
                    owner_id, campaign_id, subscription_id, first_seen_at
                ) VALUES (?, ?, ?, ?)
                """,
                (owner_id, campaign_id, subscription_id, first_seen_at),
            )

    def has_seen_drop_claim(self, owner_id: int, drop_id: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM drop_claim_seen
                WHERE owner_id = ? AND drop_id = ?
                """,
                (owner_id, drop_id),
            ).fetchone()
        return row is not None

    def mark_drop_claim_seen(
        self, owner_id: int, drop_id: str, *, first_seen_at: str
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO drop_claim_seen (
                    owner_id, drop_id, first_seen_at
                ) VALUES (?, ?, ?)
                """,
                (owner_id, drop_id, first_seen_at),
            )

    def has_seen_drop_stream(
        self, owner_id: int, subscription_id: int, stream_id: str
    ) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM drop_stream_seen
                WHERE owner_id = ? AND subscription_id = ? AND stream_id = ?
                """,
                (owner_id, subscription_id, stream_id),
            ).fetchone()
        return row is not None

    def mark_drop_stream_seen(
        self,
        owner_id: int,
        subscription_id: int,
        stream_id: str,
        *,
        first_seen_at: str,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO drop_stream_seen (
                    owner_id, subscription_id, stream_id, first_seen_at
                ) VALUES (?, ?, ?, ?)
                """,
                (owner_id, subscription_id, stream_id, first_seen_at),
            )

    # Sentinel row in drop_stream_seen: last stream-list alert pulse per sub.
    _DROP_STREAM_ALERT_ID = "__alert__"

    def get_drop_stream_alert_at(
        self, owner_id: int, subscription_id: int
    ) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT first_seen_at FROM drop_stream_seen
                WHERE owner_id = ? AND subscription_id = ? AND stream_id = ?
                """,
                (owner_id, subscription_id, self._DROP_STREAM_ALERT_ID),
            ).fetchone()
        return str(row["first_seen_at"]) if row else None

    def mark_drop_stream_alert(
        self, owner_id: int, subscription_id: int, *, at: str
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO drop_stream_seen (
                    owner_id, subscription_id, stream_id, first_seen_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(owner_id, subscription_id, stream_id)
                DO UPDATE SET first_seen_at = excluded.first_seen_at
                """,
                (owner_id, subscription_id, self._DROP_STREAM_ALERT_ID, at),
            )

    def get_chat_send_count(self, owner_id: int, day: str) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT count FROM chat_send_daily WHERE owner_id = ? AND day = ?",
                (owner_id, day),
            ).fetchone()
        return int(row["count"]) if row else 0

    def increment_chat_send_count(self, owner_id: int, day: str) -> int:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO chat_send_daily (owner_id, day, count)
                VALUES (?, ?, 1)
                ON CONFLICT(owner_id, day) DO UPDATE SET
                    count = chat_send_daily.count + 1
                """,
                (owner_id, day),
            )
            row = conn.execute(
                "SELECT count FROM chat_send_daily WHERE owner_id = ? AND day = ?",
                (owner_id, day),
            ).fetchone()
        return int(row["count"]) if row else 1

    def delete_synced_subscriptions_missing(
        self, owner_id: int, keep_twitch_user_ids: set[str], *, to_cart: bool = True
    ) -> list[str]:
        """Delete pristine (unedited) sync-origin subs not in keep set."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE owner_id = ? AND from_twitch_sync = 1
                  AND COALESCE(sync_user_edited, 0) = 0
                """,
                (owner_id,),
            ).fetchall()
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
                    deleted_at = datetime.now(timezone.utc).isoformat()
                    conn.execute(
                        """
                        INSERT INTO deleted_subscriptions_cart (
                            owner_id, is_demo, deleted_at, subscription_json
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            owner_id,
                            int(bool(sub.is_demo)),
                            deleted_at,
                            json.dumps(payload, ensure_ascii=False),
                        ),
                    )
                conn.execute(
                    "DELETE FROM subscriptions WHERE id = ? AND owner_id = ?",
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
            rows = conn.execute(
                """
                SELECT twitch_user_id, twitch_username FROM subscriptions
                WHERE owner_id = ? AND is_demo = ?
                  AND COALESCE(category_watch_prefs, '') = ''
                  AND COALESCE(release_watch_prefs, '') = ''
                  AND COALESCE(giveaway_watch_prefs, '') = ''
                  AND twitch_user_id NOT LIKE 'cw:%'
                  AND twitch_user_id NOT LIKE 'drops:%'
                  AND twitch_user_id NOT LIKE 'rel:%'
                  AND twitch_user_id NOT LIKE 'gvw:%'
                  AND twitch_user_id NOT LIKE 'ext:%'
                  AND COALESCE(stream_platform, 'twitch') = 'twitch'
                """,
                (owner_id, int(bool(is_demo))),
            ).fetchall()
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
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE owner_id = ? AND is_demo = ?
                """,
                (owner_id, int(bool(is_demo))),
            ).fetchall()
            removed = 0
            for r in rows:
                if str(r["twitch_user_id"]) not in ids:
                    continue
                sub = _row_to_sub(r)
                if to_cart:
                    payload = _subscription_cart_snapshot(sub)
                    deleted_at = datetime.now(timezone.utc).isoformat()
                    conn.execute(
                        """
                        INSERT INTO deleted_subscriptions_cart (
                            owner_id, is_demo, deleted_at, subscription_json
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            owner_id,
                            int(bool(sub.is_demo)),
                            deleted_at,
                            json.dumps(payload, ensure_ascii=False),
                        ),
                    )
                conn.execute(
                    "DELETE FROM subscriptions WHERE id = ? AND owner_id = ?",
                    (int(sub.id), owner_id),
                )
                removed += 1
            return removed

    def beta_enrollment_explicit(self, user_id: int, feature_id: str) -> bool | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT enrolled FROM user_beta_enrollments
                WHERE user_id = ? AND feature_id = ?
                """,
                (user_id, feature_id),
            ).fetchone()
        if row is None:
            return None
        return bool(row["enrolled"])

    def set_beta_enrollment(
        self, user_id: int, feature_id: str, enrolled: bool
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            if enrolled:
                conn.execute(
                    """
                    INSERT INTO user_beta_enrollments
                        (user_id, feature_id, enrolled, opted_in_at, opted_out_at)
                    VALUES (?, ?, 1, ?, NULL)
                    ON CONFLICT(user_id, feature_id) DO UPDATE SET
                        enrolled = 1,
                        opted_in_at = excluded.opted_in_at,
                        opted_out_at = NULL
                    """,
                    (user_id, feature_id, now),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO user_beta_enrollments
                        (user_id, feature_id, enrolled, opted_in_at, opted_out_at)
                    VALUES (?, ?, 0, ?, ?)
                    ON CONFLICT(user_id, feature_id) DO UPDATE SET
                        enrolled = 0,
                        opted_out_at = excluded.opted_out_at
                    """,
                    (user_id, feature_id, now, now),
                )

    def clear_beta_enrollment(self, user_id: int, feature_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM user_beta_enrollments WHERE user_id = ? AND feature_id = ?",
                (user_id, feature_id),
            )

    def list_beta_enrolled_user_ids(self, feature_ids: list[str]) -> list[int]:
        unique = list(dict.fromkeys(str(fid) for fid in feature_ids if str(fid)))
        if not unique:
            return []
        placeholders = ",".join("?" for _ in unique)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT e.user_id AS user_id
                FROM user_beta_enrollments e
                LEFT JOIN users u ON u.user_id = e.user_id
                WHERE e.enrolled = 1
                  AND e.feature_id IN ({placeholders})
                  AND COALESCE(u.bot_blocked, 0) = 0
                """,
                unique,
            ).fetchall()
        return sorted(int(r["user_id"]) for r in rows)

    def user_has_beta_enrollment(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM user_beta_enrollments
                WHERE user_id = ? AND enrolled = 1
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return row is not None

    def ensure_beta_announce_baseline(self, feature_ids: list[str]) -> None:
        unique = list(dict.fromkeys(str(fid) for fid in feature_ids if str(fid)))
        with self._conn() as conn:
            if conn.execute(
                "SELECT 1 FROM schema_flags WHERE name = ?",
                ("beta_announce_baseline_v1",),
            ).fetchone():
                return
            now = datetime.now(timezone.utc).isoformat()
            for fid in unique:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO beta_feature_announcements
                        (feature_id, announced_at)
                    VALUES (?, ?)
                    """,
                    (fid, now),
                )
            conn.execute(
                "INSERT INTO schema_flags(name) VALUES ('beta_announce_baseline_v1')"
            )

    def list_announced_beta_feature_ids(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT feature_id FROM beta_feature_announcements"
            ).fetchall()
        return [str(r["feature_id"]) for r in rows]

    def mark_beta_feature_announced(self, feature_id: str) -> None:
        fid = str(feature_id or "").strip()
        if not fid:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO beta_feature_announcements (feature_id, announced_at)
                VALUES (?, ?)
                ON CONFLICT(feature_id) DO NOTHING
                """,
                (fid, now),
            )

    @staticmethod
    def _premium_channel_from_row(row) -> PremiumChannel:
        return PremiumChannel(
            twitch_user_id=str(row["twitch_user_id"]),
            twitch_login=str(row["twitch_login"]).lower(),
            display_name=str(row["display_name"] or row["twitch_login"]),
            owner_telegram_id=int(row["owner_telegram_id"]),
            charge_id=str(row["charge_id"] or ""),
            paid_at=str(row["paid_at"] or ""),
            until_unix=int(row["until_unix"] or 0),
            canceled=bool(row["canceled"]),
        )

    def is_premium_channel_login(self, login: str) -> bool:
        key = (login or "").strip().lower()
        if not key:
            return False
        now = int(time.time())
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM premium_channels
                WHERE twitch_login = ? AND until_unix > ?
                """,
                (key, now),
            ).fetchone()
        return row is not None

    def list_premium_channel_logins(self) -> list[str]:
        now = int(time.time())
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT twitch_login FROM premium_channels
                WHERE until_unix > ?
                ORDER BY twitch_login
                """,
                (now,),
            ).fetchall()
        return [str(r["twitch_login"]).lower() for r in rows]

    def list_premium_channels(self) -> list[PremiumChannel]:
        now = int(time.time())
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels
                WHERE until_unix > ?
                ORDER BY paid_at DESC
                """,
                (now,),
            ).fetchall()
        return [self._premium_channel_from_row(r) for r in rows]

    def list_premium_channels_for_owner(self, owner_telegram_id: int) -> list[PremiumChannel]:
        now = int(time.time())
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels
                WHERE owner_telegram_id = ? AND until_unix > ?
                ORDER BY paid_at DESC
                """,
                (int(owner_telegram_id), now),
            ).fetchall()
        return [self._premium_channel_from_row(r) for r in rows]

    def get_premium_channel(self, twitch_user_id: str) -> PremiumChannel | None:
        uid = str(twitch_user_id or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels WHERE twitch_user_id = ?
                """,
                (uid,),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO premium_channels (
                    twitch_user_id, twitch_login, display_name,
                    owner_telegram_id, charge_id, paid_at,
                    until_unix, canceled, pay_reminded_until
                ) VALUES (?, ?, ?, ?, ?, datetime('now'), ?, ?, 0)
                ON CONFLICT(twitch_user_id) DO UPDATE SET
                    twitch_login = excluded.twitch_login,
                    display_name = excluded.display_name,
                    owner_telegram_id = excluded.owner_telegram_id,
                    charge_id = excluded.charge_id,
                    paid_at = datetime('now'),
                    until_unix = excluded.until_unix,
                    canceled = excluded.canceled,
                    pay_reminded_until = 0
                """,
                (
                    str(twitch_user_id),
                    str(twitch_login).strip().lower(),
                    str(display_name or twitch_login),
                    int(owner_telegram_id),
                    str(charge_id or ""),
                    int(until_unix or 0),
                    1 if canceled else 0,
                ),
            )

    def set_premium_channel_canceled(self, twitch_user_id: str, canceled: bool) -> None:
        uid = str(twitch_user_id or "").strip()
        if not uid:
            return
        with self._conn() as conn:
            conn.execute(
                "UPDATE premium_channels SET canceled = ? WHERE twitch_user_id = ?",
                (1 if canceled else 0, uid),
            )

    def get_premium_channel_by_charge(self, charge_id: str) -> PremiumChannel | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT twitch_user_id, twitch_login, display_name,
                       owner_telegram_id, charge_id, paid_at,
                       until_unix, canceled
                FROM premium_channels
                WHERE charge_id = ?
                """,
                (cid,),
            ).fetchone()
        if not row:
            return None
        return self._premium_channel_from_row(row)

    def delete_premium_channel_by_charge(self, charge_id: str) -> bool:
        cid = str(charge_id or "").strip()
        if not cid:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM premium_channels WHERE charge_id = ?",
                (cid,),
            )
            return int(cur.rowcount) > 0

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
            conn.execute(
                """
                INSERT INTO streamer_telegram_links (
                    twitch_login, url, source, chat_id, updated_at
                ) VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(twitch_login, url, source) DO UPDATE SET
                    chat_id = COALESCE(excluded.chat_id, streamer_telegram_links.chat_id),
                    updated_at = datetime('now')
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
            if src:
                rows = conn.execute(
                    """
                    SELECT DISTINCT url
                    FROM streamer_telegram_links
                    WHERE twitch_login = ? AND source = ?
                    ORDER BY url
                    """,
                    (login, src),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT url
                    FROM streamer_telegram_links
                    WHERE twitch_login = ?
                    ORDER BY url
                    """,
                    (login,),
                ).fetchall()
        return [str(r["url"]) for r in rows if r["url"]]

    def replace_curated_streamer_telegram_links(
        self, twitch_login: str, urls: list[str]
    ) -> None:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return
        wanted = sorted({str(u).strip() for u in urls if str(u or "").strip()})
        with self._conn() as conn:
            for link in wanted:
                conn.execute(
                    """
                    INSERT INTO streamer_telegram_links (
                        twitch_login, url, source, chat_id, updated_at
                    ) VALUES (?, ?, 'curated', NULL, datetime('now'))
                    ON CONFLICT(twitch_login, url, source) DO UPDATE SET
                        updated_at = datetime('now')
                    """,
                    (login, link),
                )
            if wanted:
                placeholders = ",".join("?" for _ in wanted)
                conn.execute(
                    f"""
                    DELETE FROM streamer_telegram_links
                    WHERE twitch_login = ? AND source = 'curated'
                      AND url NOT IN ({placeholders})
                    """,
                    (login, *wanted),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM streamer_telegram_links
                    WHERE twitch_login = ? AND source = 'curated'
                    """,
                    (login,),
                )
            conn.execute(
                """
                DELETE FROM streamer_telegram_links
                WHERE twitch_login = ? AND source = 'helix'
                """,
                (login,),
            )

    def get_hide_streamer_telegram_all(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT hide_streamer_telegram_all FROM users WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
        return bool(row["hide_streamer_telegram_all"]) if row else False

    def set_hide_streamer_telegram_all(self, user_id: int, hidden: bool) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE users SET
                    hide_streamer_telegram_all = ?
                WHERE user_id = ?
                """,
                (1 if hidden else 0, int(user_id)),
            )

    def is_streamer_telegram_hidden_for(
        self, user_id: int, twitch_login: str
    ) -> bool:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return False
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM streamer_telegram_hidden
                WHERE user_id = ? AND twitch_login = ?
                """,
                (int(user_id), login),
            ).fetchone()
        return row is not None

    def set_streamer_telegram_hidden_for(
        self, user_id: int, twitch_login: str, hidden: bool
    ) -> None:
        login = str(twitch_login or "").strip().lower()
        if not login:
            return
        uid = int(user_id)
        with self._conn() as conn:
            if hidden:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO streamer_telegram_hidden
                        (user_id, twitch_login) VALUES (?, ?)
                    """,
                    (uid, login),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM streamer_telegram_hidden
                    WHERE user_id = ? AND twitch_login = ?
                    """,
                    (uid, login),
                )

    def has_streamer_telegram_hides(self, user_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM streamer_telegram_hidden WHERE user_id = ? LIMIT 1",
                (int(user_id),),
            ).fetchone()
        return row is not None

    def clear_streamer_telegram_hides(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM streamer_telegram_hidden WHERE user_id = ?",
                (int(user_id),),
            )
            return int(cur.rowcount)

    def find_user_id_by_premium_charge(self, charge_id: str) -> int | None:
        from premium import parse_premium_features_blob

        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT user_id FROM users WHERE premium_stars_charge_id = ?",
                (cid,),
            ).fetchone()
            if row:
                return int(row["user_id"])
            row = conn.execute(
                """
                SELECT owner_telegram_id AS user_id
                FROM premium_channels WHERE charge_id = ?
                """,
                (cid,),
            ).fetchone()
            if row:
                return int(row["user_id"])
            row = conn.execute(
                "SELECT invitee_id AS user_id FROM referral_credits WHERE charge_id = ?",
                (cid,),
            ).fetchone()
            if row:
                return int(row["user_id"])
            row = conn.execute(
                """
                SELECT buyer_id AS user_id
                FROM premium_gifts WHERE charge_id = ?
                """,
                (cid,),
            ).fetchone()
            if row:
                return int(row["user_id"])
            for r in conn.execute(
                """
                SELECT user_id, premium_features FROM users
                WHERE instr(premium_features, ?) > 0
                """,
                (cid,),
            ).fetchall():
                _features, charges, _canceled = parse_premium_features_blob(
                    r["premium_features"] or ""
                )
                if cid in charges.values():
                    return int(r["user_id"])
            row = conn.execute(
                "SELECT user_id FROM premium_purchases WHERE charge_id = ?",
                (cid,),
            ).fetchone()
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
            existing = conn.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = ?",
                (cid,),
            ).fetchone()
            if existing:
                return self._row_to_premium_gift(existing)
            for _ in range(8):
                token = secrets.token_urlsafe(12)
                try:
                    conn.execute(
                        """
                        INSERT INTO premium_gifts (
                            token, buyer_id, kind, charge_id, stars
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (token, int(buyer_id), kind_s, cid, int(stars)),
                    )
                    row = conn.execute(
                        "SELECT * FROM premium_gifts WHERE token = ?",
                        (token,),
                    ).fetchone()
                    return self._row_to_premium_gift(row)
                except sqlite3.IntegrityError:
                    continue
            raise RuntimeError("failed to allocate premium gift token")

    def get_premium_gift(self, token: str) -> PremiumGift | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE token = ?",
                (raw,),
            ).fetchone()
        return self._row_to_premium_gift(row) if row else None

    def find_premium_gift_by_charge(self, charge_id: str) -> PremiumGift | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = ?",
                (cid,),
            ).fetchone()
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
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE token = ?",
                (raw,),
            ).fetchone()
            if not row or str(row["status"] or "") not in ("pending", "ready"):
                return None
            msg = str(row["message"] or "") if message is None else str(message)
            img = (
                str(row["image_file_id"] or "")
                if image_file_id is None
                else str(image_file_id)
            )
            conn.execute(
                """
                UPDATE premium_gifts
                SET message = ?, image_file_id = ?
                WHERE token = ?
                """,
                (msg, img, raw),
            )
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE token = ?",
                (raw,),
            ).fetchone()
        return self._row_to_premium_gift(row) if row else None

    def mark_premium_gift_ready(self, token: str) -> PremiumGift | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE premium_gifts SET status = 'ready'
                WHERE token = ? AND status = 'pending'
                """,
                (raw,),
            )
            if cur.rowcount <= 0:
                row = conn.execute(
                    "SELECT * FROM premium_gifts WHERE token = ?",
                    (raw,),
                ).fetchone()
                if row and str(row["status"] or "") == "ready":
                    return self._row_to_premium_gift(row)
                return None
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE token = ?",
                (raw,),
            ).fetchone()
        return self._row_to_premium_gift(row) if row else None

    def redeem_premium_gift(
        self, token: str, recipient_id: int, *, until_unix: int
    ) -> PremiumGift | None:
        raw = (token or "").strip()
        rid = int(recipient_id or 0)
        if not raw or rid <= 0:
            return None
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE premium_gifts
                SET status = 'redeemed',
                    recipient_id = ?,
                    until_unix = ?,
                    redeemed_at = datetime('now')
                WHERE token = ? AND status = 'ready'
                """,
                (rid, int(until_unix), raw),
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE token = ?",
                (raw,),
            ).fetchone()
        return self._row_to_premium_gift(row) if row else None

    def revoke_premium_gift_by_charge(self, charge_id: str) -> PremiumGift | None:
        cid = str(charge_id or "").strip()
        if not cid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = ?",
                (cid,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE premium_gifts SET status = 'revoked'
                WHERE charge_id = ? AND status != 'revoked'
                """,
                (cid,),
            )
            row = conn.execute(
                "SELECT * FROM premium_gifts WHERE charge_id = ?",
                (cid,),
            ).fetchone()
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
            row = conn.execute(
                """
                SELECT code, discount_percent, valid_from, valid_until, excluded_kinds
                FROM premium_promo_codes WHERE code = ?
                """,
                (key,),
            ).fetchone()
        if not row:
            return None
        return self._row_to_premium_promo(row)

    def list_active_premium_promo_codes(
        self, *, now: int | None = None
    ) -> list[PremiumPromoCode]:
        ts = int(now if now is not None else time.time())
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT code, discount_percent, valid_from, valid_until, excluded_kinds
                FROM premium_promo_codes
                WHERE valid_from <= ? AND valid_until >= ?
                ORDER BY code
                """,
                (ts, ts),
            ).fetchall()
        return [self._row_to_premium_promo(r) for r in rows]

    def has_premium_promo_redemption(self, code: str, user_id: int) -> bool:
        key = self._normalize_promo_code(code)
        if not key:
            return False
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM premium_promo_redemptions
                WHERE code = ? AND user_id = ?
                """,
                (key, user_id),
            ).fetchone()
        return row is not None

    def redeem_premium_promo(
        self, code: str, user_id: int, *, charge_id: str = ""
    ) -> bool:
        key = self._normalize_promo_code(code)
        if not key:
            return False
        now = int(time.time())
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO premium_promo_redemptions
                    (code, user_id, redeemed_at, charge_id)
                VALUES (?, ?, ?, ?)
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
            row = conn.execute(
                """
                SELECT referrer_id, invitee_id, charge_id, stars_paid, commission_stars
                FROM referral_credits WHERE charge_id = ?
                """,
                (cid,),
            ).fetchone()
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
            cur = conn.execute(
                "DELETE FROM referral_credits WHERE charge_id = ?",
                (cid,),
            )
            return int(cur.rowcount) > 0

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
            row = conn.execute(
                """
                SELECT token FROM alert_share_tokens
                WHERE source_sub_id = ? AND purpose = ?
                """,
                (int(source_sub_id), purpose),
            ).fetchone()
            if row:
                token = str(row["token"])
                conn.execute(
                    """
                    UPDATE alert_share_tokens
                    SET owner_id = ?, snapshot_json = ?
                    WHERE token = ?
                    """,
                    (int(owner_id), payload, token),
                )
                return token
            for _ in range(8):
                token = secrets.token_urlsafe(12)
                try:
                    conn.execute(
                        """
                        INSERT INTO alert_share_tokens (
                            token, owner_id, source_sub_id, snapshot_json, purpose
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (token, int(owner_id), int(source_sub_id), payload, purpose),
                    )
                    return token
                except sqlite3.IntegrityError:
                    continue
            raise RuntimeError("failed to allocate alert share token")

    def get_alert_share_snapshot(self, token: str) -> dict[str, Any] | None:
        raw = (token or "").strip()
        if not raw:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT snapshot_json FROM alert_share_tokens
                WHERE token = ?
                """,
                (raw,),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO pending_alert_jobs (
                    job_name, kind, sub_id, due_at, payload_json
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(job_name) DO UPDATE SET
                    kind = excluded.kind,
                    sub_id = excluded.sub_id,
                    due_at = excluded.due_at,
                    payload_json = excluded.payload_json
                """,
                (name, kind, int(sub_id), due_at, blob),
            )

    def delete_pending_alert_job(self, job_name: str) -> bool:
        name = (job_name or "").strip()
        if not name:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM pending_alert_jobs WHERE job_name = ?",
                (name,),
            )
            return cur.rowcount > 0

    def has_pending_alert_job(self, job_name: str) -> bool:
        name = (job_name or "").strip()
        if not name:
            return False
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM pending_alert_jobs WHERE job_name = ? LIMIT 1",
                (name,),
            ).fetchone()
        return row is not None

    def list_pending_alert_jobs(self) -> list:
        from db.models import PendingAlertJob

        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT job_name, kind, sub_id, due_at, payload_json
                FROM pending_alert_jobs
                ORDER BY due_at
                """
            ).fetchall()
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
                cur = conn.execute(
                    """
                    INSERT INTO ai_clips_jobs (owner_id, vod_id, vod_title, status)
                    VALUES (?, ?, ?, 'queued')
                    """,
                    (int(owner_id), str(vod_id), str(vod_title or "")[:200]),
                )
                return int(cur.lastrowid)
        except sqlite3.IntegrityError:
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
        sets: list[str] = ["updated_at = datetime('now')"]
        args: list[object] = []
        if status is not None:
            sets.append("status = ?")
            args.append(status)
        if peaks_json is not None:
            sets.append("peaks_json = ?")
            args.append(peaks_json)
        if clips_json is not None:
            sets.append("clips_json = ?")
            args.append(clips_json)
        if error is not None:
            sets.append("error = ?")
            args.append(error)
        if progress_pct is not None:
            sets.append("progress_pct = ?")
            args.append(max(0, min(100, int(progress_pct))))
        if len(sets) == 1:
            return
        args.append(int(job_id))
        with self._conn() as conn:
            conn.execute(
                f"UPDATE ai_clips_jobs SET {', '.join(sets)} WHERE id = ?",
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
            progress_pct=int(row["progress_pct"] or 0)
            if "progress_pct" in row.keys()
            else 0,
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_ai_clips_job(self, job_id: int):
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs WHERE id = ?
                """,
                (int(job_id),),
            ).fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def get_done_ai_clips_job(self, owner_id: int, *, vod_id: str):
        vid = str(vod_id or "").strip()
        if not vid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = ? AND vod_id = ? AND status = 'done'
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id), vid),
            ).fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def get_active_ai_clips_job(self, owner_id: int):
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = ?
                  AND status IN ('queued', 'analyzing', 'creating')
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id),),
            ).fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def get_active_ai_clips_job_for_vod(self, owner_id: int, *, vod_id: str):
        vid = str(vod_id or "").strip()
        if not vid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = ? AND vod_id = ?
                  AND status IN ('queued', 'analyzing', 'creating')
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id), vid),
            ).fetchone()
        if not row:
            return None
        return self._ai_clips_job_from_row(row)

    def list_active_ai_clips_jobs(self, owner_id: int) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE owner_id = ?
                  AND status IN ('queued', 'analyzing', 'creating')
                ORDER BY id
                """,
                (int(owner_id),),
            ).fetchall()
        return [self._ai_clips_job_from_row(r) for r in rows]

    def list_resumable_ai_clips_jobs(self) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, owner_id, vod_id, vod_title, status,
                       peaks_json, clips_json, error, progress_pct,
                       created_at, updated_at
                FROM ai_clips_jobs
                WHERE status IN ('queued', 'analyzing', 'creating')
                ORDER BY id
                """
            ).fetchall()
        return [self._ai_clips_job_from_row(r) for r in rows]

    def count_active_ai_clips_jobs(self, *, owner_id: int | None = None) -> int:
        with self._conn() as conn:
            if owner_id is None:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM ai_clips_jobs
                    WHERE status IN ('queued', 'analyzing', 'creating')
                    """
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM ai_clips_jobs
                    WHERE status IN ('queued', 'analyzing', 'creating')
                      AND owner_id = ?
                    """,
                    (int(owner_id),),
                ).fetchone()
        return int(row["n"] if row else 0)

    def _ai_clips_auto_from_row(self, row):
        from db.models import AiClipsAuto

        return AiClipsAuto(
            owner_id=int(row["owner_id"]),
            enabled=bool(int(row["enabled"] or 0)),
            twitch_user_id=str(row["twitch_user_id"] or ""),
            last_vod_id=str(row["last_vod_id"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_ai_clips_auto(self, owner_id: int):
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT owner_id, enabled, twitch_user_id, last_vod_id, updated_at
                FROM ai_clips_auto WHERE owner_id = ?
                """,
                (int(owner_id),),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO ai_clips_auto (
                    owner_id, enabled, twitch_user_id, last_vod_id, updated_at
                ) VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    twitch_user_id = CASE
                        WHEN excluded.twitch_user_id != '' THEN excluded.twitch_user_id
                        ELSE ai_clips_auto.twitch_user_id
                    END,
                    last_vod_id = CASE
                        WHEN excluded.last_vod_id != '' THEN excluded.last_vod_id
                        ELSE ai_clips_auto.last_vod_id
                    END,
                    updated_at = datetime('now')
                """,
                (
                    int(owner_id),
                    1 if enabled else 0,
                    str(twitch_user_id or ""),
                    str(last_vod_id or ""),
                ),
            )

    def update_ai_clips_auto_last_vod(
        self, owner_id: int, *, last_vod_id: str
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE ai_clips_auto
                SET last_vod_id = ?, updated_at = datetime('now')
                WHERE owner_id = ?
                """,
                (str(last_vod_id or ""), int(owner_id)),
            )

    def list_enabled_ai_clips_auto(self) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT owner_id, enabled, twitch_user_id, last_vod_id, updated_at
                FROM ai_clips_auto
                WHERE enabled = 1
                ORDER BY owner_id
                """
            ).fetchall()
        return [self._ai_clips_auto_from_row(r) for r in rows]

    def create_clip_compilation_job(
        self, owner_id: int, *, period: str, token: str
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO clip_compilation_jobs
                    (owner_id, period, status, token)
                VALUES (?, ?, 'queued', ?)
                """,
                (int(owner_id), str(period or ""), str(token or "")),
            )
            return int(cur.lastrowid)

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
        sets: list[str] = ["updated_at = datetime('now')"]
        args: list[object] = []
        if status is not None:
            sets.append("status = ?")
            args.append(status)
        if path is not None:
            sets.append("path = ?")
            args.append(path)
        if error is not None:
            sets.append("error = ?")
            args.append(error)
        if progress_pct is not None:
            sets.append("progress_pct = ?")
            args.append(max(0, min(100, int(progress_pct))))
        if expires_at is not None:
            sets.append("expires_at = ?")
            args.append(expires_at)
        if len(sets) == 1:
            return
        args.append(int(job_id))
        with self._conn() as conn:
            conn.execute(
                f"UPDATE clip_compilation_jobs SET {', '.join(sets)} WHERE id = ?",
                args,
            )

    def _clip_compilation_job_from_row(self, row):
        from db.models import ClipCompilationJob

        return ClipCompilationJob(
            id=int(row["id"]),
            owner_id=int(row["owner_id"]),
            period=str(row["period"] or ""),
            status=str(row["status"] or ""),
            token=str(row["token"] or ""),
            path=str(row["path"] or ""),
            error=str(row["error"] or ""),
            progress_pct=int(row["progress_pct"] or 0),
            expires_at=str(row["expires_at"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def get_clip_compilation_job(self, job_id: int):
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs WHERE id = ?
                """,
                (int(job_id),),
            ).fetchone()
        if not row:
            return None
        return self._clip_compilation_job_from_row(row)

    def get_active_clip_compilation_job(self, owner_id: int):
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE owner_id = ?
                  AND status IN ('queued', 'fetching', 'building')
                ORDER BY id DESC
                LIMIT 1
                """,
                (int(owner_id),),
            ).fetchone()
        if not row:
            return None
        return self._clip_compilation_job_from_row(row)

    def get_clip_compilation_by_token(self, token: str):
        tok = str(token or "").strip()
        if not tok:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE token = ? AND status = 'done'
                ORDER BY id DESC
                LIMIT 1
                """,
                (tok,),
            ).fetchone()
        if not row:
            return None
        return self._clip_compilation_job_from_row(row)

    def list_resumable_clip_compilation_jobs(self) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE status IN ('queued', 'fetching', 'building')
                ORDER BY id
                """
            ).fetchall()
        return [self._clip_compilation_job_from_row(r) for r in rows]

    def list_expired_clip_compilation_jobs(self, *, now_iso: str | None = None) -> list:
        now = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, owner_id, period, status, token, path, error,
                       progress_pct, expires_at, created_at, updated_at
                FROM clip_compilation_jobs
                WHERE status = 'done'
                  AND expires_at != ''
                  AND expires_at <= ?
                ORDER BY id
                """,
                (now,),
            ).fetchall()
        return [self._clip_compilation_job_from_row(r) for r in rows]

    def delete_clip_compilation_job(self, job_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM clip_compilation_jobs WHERE id = ?",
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
            row = conn.execute(
                """
                SELECT 1 AS ok FROM users
                WHERE COALESCE(global_ignore_igdb, '[]') NOT IN ('', '[]')
                LIMIT 1
                """
            ).fetchone()
        return bool(row)

    def has_any_game_cover_subs(self) -> bool:
        from twitch import GAME_COVER_IMAGE_ID

        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT 1 AS ok FROM subscriptions
                WHERE image_file_id = ?
                LIMIT 1
                """,
                (GAME_COVER_IMAGE_ID,),
            ).fetchone()
        return bool(row)

    def igdb_table_count(self, table: str) -> int:
        if table not in self._IGDB_TABLES:
            raise ValueError(table)
        with self._conn() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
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
        placeholders = ", ".join("?" for _ in columns)
        cols = ", ".join(columns)
        pk_list = ", ".join(pk)
        non_pk = [c for c in columns if c not in pk]
        if non_pk:
            set_clause = ", ".join(f"{c} = excluded.{c}" for c in non_pk)
            upsert_sql = (
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT ({pk_list}) DO UPDATE SET {set_clause}"
            )
        else:
            upsert_sql = (
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT ({pk_list}) DO NOTHING"
            )
        if len(pk) == 1:
            pk0 = pk[0]
            # twitch_uid / steam_uid are TEXT PKs; numeric ids are INTEGER.
            pk_type = "TEXT" if pk0 in ("twitch_uid", "steam_uid") else "INTEGER"
            temp_ddl = (
                f"CREATE TEMP TABLE _igdb_dump_ids ({pk0} {pk_type} PRIMARY KEY)"
            )
            temp_ins = (
                f"INSERT OR IGNORE INTO _igdb_dump_ids ({pk0}) VALUES (?)"
            )
            delete_sql = (
                f"DELETE FROM {table} WHERE {pk0} NOT IN "
                f"(SELECT {pk0} FROM _igdb_dump_ids)"
            )
            pk_idx = columns.index(pk0)

            def pk_tuples(batch: list[tuple]) -> list[tuple]:
                return [(row[pk_idx],) for row in batch]

        else:
            temp_ddl = (
                "CREATE TEMP TABLE _igdb_dump_ids ("
                "game_id INTEGER NOT NULL, company_id INTEGER NOT NULL, "
                "PRIMARY KEY (game_id, company_id))"
            )
            temp_ins = (
                "INSERT OR IGNORE INTO _igdb_dump_ids (game_id, company_id) "
                "VALUES (?, ?)"
            )
            delete_sql = (
                f"DELETE FROM {table} WHERE NOT EXISTS ("
                "SELECT 1 FROM _igdb_dump_ids d "
                f"WHERE d.game_id = {table}.game_id "
                f"AND d.company_id = {table}.company_id)"
            )
            gi, ci = columns.index("game_id"), columns.index("company_id")

            def pk_tuples(batch: list[tuple]) -> list[tuple]:
                return [(row[gi], row[ci]) for row in batch]

        seen = 0
        with self._conn() as conn:
            before = int(
                conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                or 0
            )
            conn.execute("DROP TABLE IF EXISTS _igdb_dump_ids")
            conn.execute(temp_ddl)
            for batch in row_batches:
                if not batch:
                    continue
                conn.executemany(upsert_sql, batch)
                conn.executemany(temp_ins, pk_tuples(batch))
                seen += len(batch)
            cur = conn.execute(delete_sql)
            deleted = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            after = int(
                conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                or 0
            )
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
            conn.execute(
                """
                INSERT INTO igdb_dump_state
                    (endpoint, dump_updated_at, synced_at, row_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    dump_updated_at = excluded.dump_updated_at,
                    synced_at = excluded.synced_at,
                    row_count = excluded.row_count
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
            row = conn.execute(
                """
                SELECT dump_updated_at, synced_at, row_count
                FROM igdb_dump_state WHERE endpoint = ?
                """,
                (str(endpoint),),
            ).fetchone()
        if not row:
            return None
        return {
            "dump_updated_at": int(row["dump_updated_at"] or 0),
            "synced_at": int(row["synced_at"] or 0),
            "row_count": int(row["row_count"] or 0),
        }

    def get_stream_poll_snapshot(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM stream_poll_snapshot WHERE id = 1"
            ).fetchone()
        if not row:
            return None
        raw = row["payload"]
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def set_stream_poll_snapshot(self, payload: dict[str, Any]) -> None:
        blob = json.dumps(payload if isinstance(payload, dict) else {})
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO stream_poll_snapshot (id, payload, updated_at)
                VALUES (1, ?, datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = datetime('now')
                """,
                (blob,),
            )

    def get_schedule_day_snapshot(
        self, twitch_user_id: str
    ) -> dict[str, list[dict[str, str]]] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT days_json FROM schedule_day_snapshot WHERE twitch_user_id = ?",
                (str(twitch_user_id),),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO schedule_day_snapshot (twitch_user_id, days_json, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(twitch_user_id) DO UPDATE SET
                    days_json = excluded.days_json,
                    updated_at = datetime('now')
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
            conn.execute(
                "UPDATE subscriptions SET schedule_cancel_notified_days = ? WHERE id = ?",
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
        where = " AND ".join(["name LIKE ? COLLATE NOCASE"] * len(tokens))
        params: list[Any] = [f"%{t}%" for t in tokens]
        params.append(lim)
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT id, name FROM {table}
                WHERE {where}
                ORDER BY LENGTH(name) ASC, name COLLATE NOCASE ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [{"id": int(r["id"]), "name": str(r["name"])} for r in rows]

    def igdb_game_meta_for_twitch(self, twitch_uid: str) -> dict[str, Any] | None:
        uid = str(twitch_uid or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            ext = conn.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = ?",
                (uid,),
            ).fetchone()
            if not ext:
                return None
            game_id = int(ext["game_id"])
            game = conn.execute(
                "SELECT genres, game_modes FROM igdb_games WHERE id = ?",
                (game_id,),
            ).fetchone()
            if not game:
                return None
            inv = conn.execute(
                """
                SELECT company_id, is_developer, is_publisher
                FROM igdb_involved WHERE game_id = ?
                """,
                (game_id,),
            ).fetchall()

        def _ids(raw: str) -> list[int]:
            return [int(x) for x in str(raw or "").split(",") if x.isdigit()]

        developers: list[int] = []
        publishers: list[int] = []
        for row in inv:
            cid = int(row["company_id"])
            if int(row["is_developer"] or 0):
                developers.append(cid)
            if int(row["is_publisher"] or 0):
                publishers.append(cid)
        return {
            "genres": _ids(game["genres"]),
            "game_modes": _ids(game["game_modes"]),
            "developers": developers,
            "publishers": publishers,
        }

    def _igdb_twitch_game_rows(self, sql: str, params: tuple, n: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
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
            WHERE g.version_parent IS NULL AND TRIM(g.name) != ''
            ORDER BY RANDOM()
            LIMIT ?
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
              AND TRIM(g.name) != ''
              AND g.first_release_date IS NOT NULL
            ORDER BY g.first_release_date DESC
            LIMIT ?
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
            WHERE g.version_parent IS NULL AND TRIM(g.name) != ''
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
            ext = conn.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = ?",
                (uid,),
            ).fetchone()
            if not ext:
                return None
            game_id = int(ext["game_id"])
            game = conn.execute(
                "SELECT cover_id FROM igdb_games WHERE id = ?",
                (game_id,),
            ).fetchone()
            cover_id = int(game["cover_id"]) if game and game["cover_id"] is not None else None
            if cover_id:
                row = conn.execute(
                    "SELECT image_id FROM igdb_covers WHERE id = ?",
                    (cover_id,),
                ).fetchone()
                if row and row["image_id"]:
                    return str(row["image_id"]).strip() or None
            row = conn.execute(
                """
                SELECT image_id FROM igdb_covers
                WHERE game_id = ? AND TRIM(image_id) != ''
                LIMIT 1
                """,
                (game_id,),
            ).fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
            row = conn.execute(
                """
                SELECT image_id FROM igdb_artworks
                WHERE game_id = ? AND TRIM(image_id) != ''
                LIMIT 1
                """,
                (game_id,),
            ).fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
        return None

    def igdb_summary_for_twitch(self, twitch_uid: str) -> str | None:
        uid = str(twitch_uid or "").strip()
        if not uid:
            return None
        with self._conn() as conn:
            ext = conn.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = ?",
                (uid,),
            ).fetchone()
            if not ext:
                return None
            game = conn.execute(
                "SELECT summary FROM igdb_games WHERE id = ?",
                (int(ext["game_id"]),),
            ).fetchone()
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
            row = conn.execute(
                """
                SELECT translated FROM igdb_summary_translations
                WHERE source_hash = ? AND lang = ?
                """,
                (h, loc),
            ).fetchone()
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
            conn.execute(
                """
                INSERT INTO igdb_summary_translations (source_hash, lang, translated)
                VALUES (?, ?, ?)
                ON CONFLICT(source_hash, lang) DO UPDATE SET translated = excluded.translated
                """,
                (h, loc, text),
            )

    def get_ai_game_cover(self, twitch_game_id: str) -> dict[str, Any] | None:
        gid = str(twitch_game_id or "").strip()
        if not gid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT twitch_game_id, game_name, image_bytes, content_type, model
                FROM ai_game_covers WHERE twitch_game_id = ?
                """,
                (gid,),
            ).fetchone()
        if not row:
            return None
        raw = row["image_bytes"]
        if raw is None:
            return None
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
            conn.execute(
                """
                INSERT INTO ai_game_covers (
                    twitch_game_id, game_name, image_bytes, content_type, model
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(twitch_game_id) DO UPDATE SET
                    game_name = excluded.game_name,
                    image_bytes = excluded.image_bytes,
                    content_type = excluded.content_type,
                    model = excluded.model,
                    created_at = datetime('now')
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
            ext = conn.execute(
                "SELECT game_id FROM igdb_external_twitch WHERE twitch_uid = ?",
                (uid,),
            ).fetchone()
            if not ext:
                return out
            game_id = int(ext["game_id"])
            game = conn.execute(
                "SELECT slug FROM igdb_games WHERE id = ?",
                (game_id,),
            ).fetchone()
            if game:
                slug = str(game["slug"] or "").strip().lower()
                if slug:
                    out["slug"] = slug
            steam = conn.execute(
                """
                SELECT steam_uid FROM igdb_external_steam
                WHERE game_id = ?
                ORDER BY LENGTH(steam_uid) ASC, steam_uid ASC
                LIMIT 1
                """,
                (game_id,),
            ).fetchone()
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
            steam = conn.execute(
                """
                SELECT steam_uid FROM igdb_external_steam
                WHERE game_id = ?
                ORDER BY LENGTH(steam_uid) ASC, steam_uid ASC
                LIMIT 1
                """,
                (gid,),
            ).fetchone()
        if not steam:
            return None
        app_id = str(steam["steam_uid"] or "").strip()
        return app_id if app_id.isdigit() else None

    def igdb_game_id_for_steam_app(self, steam_app_id: str | int) -> int | None:
        """IGDB game id for a Steam App ID (shortest steam_uid match preferred)."""
        aid = str(steam_app_id or "").strip()
        if not aid.isdigit():
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT game_id FROM igdb_external_steam
                WHERE steam_uid = ?
                ORDER BY game_id ASC
                LIMIT 1
                """,
                (aid,),
            ).fetchone()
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
            # Exact title hits first (all of them, up to 20) so duplicate names
            # like several "The Cube" are not truncated by LIMIT before Mundfish.
            exact_rows = conn.execute(
                """
                SELECT id, name, first_release_date, cover_id, summary,
                       total_rating_count
                FROM igdb_games
                WHERE name = ? COLLATE NOCASE
                ORDER BY name COLLATE NOCASE ASC, id ASC
                LIMIT 20
                """,
                (q_exact,),
            ).fetchall()
            exact = [self._igdb_game_row(r) for r in exact_rows]
            if len(exact) >= lim:
                return exact
            exclude = {int(g["id"]) for g in exact}
            by_id: dict[int, dict[str, Any]] = {}
            for tokens in token_sets:
                where = " AND ".join(["name LIKE ? COLLATE NOCASE"] * len(tokens))
                params: list[Any] = [f"%{t}%" for t in tokens]
                if exclude:
                    where += f" AND id NOT IN ({','.join('?' * len(exclude))})"
                    params.extend(sorted(exclude))
                params.append(pool_cap)
                fuzzy_rows = conn.execute(
                    f"""
                    SELECT id, name, first_release_date, cover_id, summary,
                           total_rating_count
                    FROM igdb_games
                    WHERE {where}
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                for r in fuzzy_rows:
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
            conn.executemany(
                """
                INSERT INTO igdb_games (
                    id, name, first_release_date, cover_id, summary, slug
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    name = excluded.name,
                    first_release_date = COALESCE(
                        excluded.first_release_date, igdb_games.first_release_date
                    ),
                    cover_id = COALESCE(excluded.cover_id, igdb_games.cover_id),
                    summary = CASE
                        WHEN excluded.summary != '' THEN excluded.summary
                        ELSE igdb_games.summary
                    END,
                    slug = CASE
                        WHEN excluded.slug != '' THEN excluded.slug
                        ELSE igdb_games.slug
                    END
                """,
                game_rows,
            )
            if cover_rows:
                conn.executemany(
                    """
                    INSERT INTO igdb_covers (id, game_id, image_id)
                    VALUES (?, ?, ?)
                    ON CONFLICT (id) DO UPDATE SET
                        game_id = excluded.game_id,
                        image_id = excluded.image_id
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
            if platforms:
                conn.executemany(
                    """
                    INSERT INTO igdb_platforms (id, name) VALUES (?, ?)
                    ON CONFLICT (id) DO UPDATE SET name = excluded.name
                    """,
                    list(platforms.items()),
                )
            conn.executemany(
                """
                INSERT INTO igdb_release_dates
                    (id, game_id, platform_id, date, human)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    game_id = excluded.game_id,
                    platform_id = excluded.platform_id,
                    date = excluded.date,
                    human = excluded.human
                """,
                date_rows,
            )
            conn.commit()

    def igdb_twitch_uids_for_game(self, game_id: int) -> list[str]:
        """Twitch category ids for an IGDB game; editions fall back to version_parent."""
        gid = int(game_id or 0)
        if gid <= 0:
            return []

        def _uids(conn, target: int) -> list[str]:
            rows = conn.execute(
                """
                SELECT twitch_uid FROM igdb_external_twitch
                WHERE game_id = ?
                ORDER BY twitch_uid
                """,
                (target,),
            ).fetchall()
            return [
                str(r["twitch_uid"]).strip()
                for r in rows
                if str(r["twitch_uid"] or "").strip()
            ]

        with self._conn() as conn:
            uids = _uids(conn, gid)
            if uids:
                return uids
            row = conn.execute(
                "SELECT version_parent FROM igdb_games WHERE id = ?",
                (gid,),
            ).fetchone()
            try:
                parent = int(row["version_parent"] or 0) if row else 0
            except (TypeError, ValueError, KeyError):
                parent = 0
            if parent <= 0 or parent == gid:
                return []
            return _uids(conn, parent)

    def igdb_company_labels_for_games(
        self, game_ids: list[int]
    ) -> dict[int, str]:
        """Publisher name per game, else developer (search-hit disambiguation)."""
        ids = sorted({int(g) for g in game_ids if int(g or 0) > 0})
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT i.game_id, c.name, i.is_publisher, i.is_developer
                FROM igdb_involved i
                JOIN igdb_companies c ON c.id = i.company_id
                WHERE i.game_id IN ({placeholders})
                  AND (i.is_publisher = 1 OR i.is_developer = 1)
                  AND TRIM(c.name) != ''
                ORDER BY i.game_id ASC,
                         i.is_publisher DESC,
                         c.name COLLATE NOCASE ASC
                """,
                ids,
            ).fetchall()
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
            rows = conn.execute(
                """
                SELECT c.name, i.is_publisher, i.is_developer
                FROM igdb_involved i
                JOIN igdb_companies c ON c.id = i.company_id
                WHERE i.game_id = ?
                  AND (i.is_publisher = 1 OR i.is_developer = 1)
                  AND TRIM(c.name) != ''
                ORDER BY i.is_publisher DESC, c.name COLLATE NOCASE ASC
                """,
                (gid,),
            ).fetchall()
        pubs: list[str] = []
        devs: list[str] = []
        for r in rows:
            name = str(r["name"] or "").strip()
            if not name:
                continue
            if int(r["is_publisher"] or 0) and name not in pubs:
                pubs.append(name)
            if int(r["is_developer"] or 0) and name not in devs:
                devs.append(name)
        return (", ".join(pubs), ", ".join(devs))

    def igdb_genre_names_for_game(self, game_id: int) -> list[str]:
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        with self._conn() as conn:
            game = conn.execute(
                "SELECT genres FROM igdb_games WHERE id = ?",
                (gid,),
            ).fetchone()
            if not game:
                return []
            ids = [
                int(x)
                for x in str(game["genres"] or "").split(",")
                if x.strip().isdigit()
            ]
            if not ids:
                return []
            placeholders = ",".join("?" * len(ids))
            rows = conn.execute(
                f"""
                SELECT name FROM igdb_genres
                WHERE id IN ({placeholders}) AND TRIM(name) != ''
                ORDER BY name COLLATE NOCASE ASC
                """,
                ids,
            ).fetchall()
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
        placeholders = ",".join("?" * len(uids))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT e.twitch_uid, c.name, i.is_publisher, i.is_developer
                FROM igdb_external_twitch e
                JOIN igdb_involved i ON i.game_id = e.game_id
                JOIN igdb_companies c ON c.id = i.company_id
                WHERE e.twitch_uid IN ({placeholders})
                  AND (i.is_publisher = 1 OR i.is_developer = 1)
                  AND TRIM(c.name) != ''
                ORDER BY e.twitch_uid ASC,
                         i.is_publisher DESC,
                         c.name COLLATE NOCASE ASC
                """,
                uids,
            ).fetchall()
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
            r = conn.execute(
                """
                SELECT id, name, slug, first_release_date, cover_id, summary
                FROM igdb_games WHERE id = ?
                """,
                (gid,),
            ).fetchone()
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
            game = conn.execute(
                "SELECT cover_id FROM igdb_games WHERE id = ?",
                (gid,),
            ).fetchone()
            cover_id = (
                int(game["cover_id"]) if game and game["cover_id"] is not None else None
            )
            if cover_id:
                row = conn.execute(
                    "SELECT image_id FROM igdb_covers WHERE id = ?",
                    (cover_id,),
                ).fetchone()
                if row and row["image_id"]:
                    return str(row["image_id"]).strip() or None
            row = conn.execute(
                """
                SELECT image_id FROM igdb_covers
                WHERE game_id = ? AND TRIM(image_id) != ''
                LIMIT 1
                """,
                (gid,),
            ).fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
            row = conn.execute(
                """
                SELECT image_id FROM igdb_artworks
                WHERE game_id = ? AND TRIM(image_id) != ''
                LIMIT 1
                """,
                (gid,),
            ).fetchone()
            if row and row["image_id"]:
                return str(row["image_id"]).strip() or None
        return None

    def igdb_release_dates_for_game(self, game_id: int) -> list[dict[str, Any]]:
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT rd.id, rd.game_id, rd.platform_id, rd.date, rd.human,
                       COALESCE(p.name, '') AS platform_name
                FROM igdb_release_dates rd
                LEFT JOIN igdb_platforms p ON p.id = rd.platform_id
                WHERE rd.game_id = ? AND rd.date IS NOT NULL
                ORDER BY rd.date ASC, platform_name COLLATE NOCASE ASC
                """,
                (gid,),
            ).fetchall()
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
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(release_watch_prefs, '') != ''
                ORDER BY id
                """
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def get_giveaway_watch_subscriptions(self) -> list[Subscription]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE COALESCE(giveaway_watch_prefs, '') != ''
                ORDER BY id
                """
            ).fetchall()
        return [_row_to_sub(r) for r in rows]

    def igdb_platforms_for_game(self, game_id: int) -> list[dict[str, Any]]:
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT rd.platform_id,
                       COALESCE(p.name, '') AS platform_name
                FROM igdb_release_dates rd
                LEFT JOIN igdb_platforms p ON p.id = rd.platform_id
                WHERE rd.game_id = ?
                ORDER BY platform_name COLLATE NOCASE ASC
                """,
                (gid,),
            ).fetchall()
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
