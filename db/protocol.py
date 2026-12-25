from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from .models import (
    AlertDeliveryLogEntry,
    AlertHistoryEntry,
    AiClipsAuto,
    AiClipsJob,
    ClipCompilationJob,
    BotStats,
    AudioWatch,
    ChatAuth,
    CollabAlert,
    DeletedSubscriptionCartItem,
    DonationAlertsAuth,
    DropsAuth,
    ChannelStatsSample,
    StreamCategoryMark,
    VodProxyLink,
    ChannelStatsTrack,
    MaxDestination,
    MaxLinkCode,
    MaxUser,
    FollowMonitor,
    FollowMonitorEvent,
    FollowMonitorFollower,
    GiveawaysPrefs,
    PremiumChannel,
    PremiumGift,
    PremiumPromoCode,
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
)

class Database(Protocol):
    def ping(self) -> bool:
        """Return True if the database accepts a trivial query."""
        ...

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
    ) -> int: ...

    def set_last_message_id(
        self,
        sub_id: int,
        message_id: int | None,
        *,
        companion_message_id: int | None = None,
    ) -> None: ...

    def set_pinned_message_id(self, sub_id: int, message_id: int | None) -> None: ...

    def get_subs_due_previous_message_purge(
        self, older_than: datetime
    ) -> list[Subscription]: ...

    def set_notify_cooldown(self, sub_id: int, minutes: int) -> None: ...

    def clear_notify_cooldown(self, sub_id: int) -> None: ...

    def set_last_schedule_reminder_segment(
        self, sub_id: int, segment_id: str, *, day: str | None = None
    ) -> None: ...

    def get_subscription_by_id(self, sub_id: int) -> Subscription | None: ...

    def get_subscriptions_by_owner(self, owner_id: int) -> list[Subscription]: ...

    def get_subscription(self, sub_id: int, owner_id: int) -> Subscription | None: ...

    def list_subscriptions_with_chat_button(self) -> list[Subscription]: ...

    def disable_all_chat_buttons(self) -> int: ...

    def list_alert_delivery_log_for_subscription(
        self, subscription_id: int
    ) -> list[AlertDeliveryLogEntry]: ...

    def get_unique_schedule_reminder_twitch_ids(self) -> list[str]: ...

    def toggle_subscription(self, sub_id: int, owner_id: int) -> bool | None: ...

    def enable_all_subscriptions(
        self, owner_id: int, *, demo: bool = False, max_count: int | None = None
    ) -> int: ...

    def delete_subscription(self, sub_id: int, owner_id: int, *, to_cart: bool = True) -> bool: ...

    def list_deleted_subscriptions(
        self,
        owner_id: int,
        *,
        days: int,
        is_demo: bool,
        limit: int = 100,
    ) -> list[DeletedSubscriptionCartItem]: ...

    def restore_deleted_subscriptions(
        self,
        owner_id: int,
        cart_ids: list[int],
        *,
        days: int,
        is_demo: bool,
        max_enabled: int | None = None,
    ) -> tuple[int, int]: ...

    def discard_deleted_subscriptions(
        self,
        owner_id: int,
        cart_ids: list[int],
        *,
        is_demo: bool,
    ) -> int: ...

    def update_subscription(self, sub_id: int, owner_id: int, **fields: object) -> bool: ...

    def get_user_locale(self, user_id: int) -> str | None: ...

    def get_user_locales(self, user_ids: list[int]) -> dict[int, str | None]: ...

    def set_user_locale(self, user_id: int, locale: str) -> None: ...

    def get_user_start_arg(self, user_id: int) -> str: ...

    def set_user_start_arg(self, user_id: int, start_arg: str) -> None: ...

    def get_unique_twitch_user_ids(self) -> list[str]: ...

    def get_enabled_external_live_subscriptions(self) -> list[Subscription]: ...

    def get_enabled_team_subscriptions(self) -> list[Subscription]: ...

    def get_enabled_category_watch_subscriptions(self) -> list[Subscription]: ...

    def has_any_category_watch_digest(self) -> bool: ...

    def get_enabled_drops_subscriptions(self) -> list[Subscription]: ...

    def get_release_watch_subscriptions(self) -> list[Subscription]: ...

    def get_giveaway_watch_subscriptions(self) -> list[Subscription]: ...

    def set_category_watch_live_state(
        self, sub_id: int, live_ids: list[str], *, primed: bool
    ) -> None: ...

    def get_enabled_by_twitch_user_id(self, twitch_user_id: str) -> list[Subscription]: ...

    def get_subs_with_pinned_message(
        self, twitch_user_id: str | None = None
    ) -> list[Subscription]: ...

    def get_all_owner_ids(self) -> list[int]: ...

    def get_owners_with_enabled_subscriptions(self) -> list[int]: ...

    def upsert_user(self, user_id: int) -> None: ...

    def remember_username(self, user_id: int, username: str) -> None: ...

    def get_user_id_by_username(self, username: str) -> int | None: ...

    def remember_display_name(
        self, user_id: int, first_name: str, last_name: str = ""
    ) -> None: ...

    def find_users_by_display_name(
        self, query: str, *, limit: int = 25
    ) -> list[dict]: ...

    def add_chat_publisher(
        self, chat_id: int, user_id: int, granted_by: int
    ) -> None: ...

    def remove_chat_publisher(self, chat_id: int, user_id: int) -> bool: ...

    def list_chat_publishers(self, chat_id: int) -> list[int]: ...

    def is_chat_publisher(self, chat_id: int, user_id: int) -> bool: ...

    def list_chat_ids_granted_by(self, granted_by: int) -> list[int]: ...

    def touch_user_interaction(
        self, user_id: int, *, at_unix: int | None = None
    ) -> None: ...

    def get_user_first_seen(self, user_id: int) -> datetime | None: ...

    def user_exists(self, user_id: int) -> bool: ...

    def count_users(self) -> int: ...

    def list_lucky_monthly_candidate_ids(self) -> list[int]: ...

    def count_new_users_since(self, since: datetime) -> int: ...

    def count_new_users_between(self, since: datetime, until: datetime) -> int: ...

    def count_stars_payers_since(self, since: datetime) -> int: ...

    def count_stars_payers_between(self, since: datetime, until: datetime) -> int: ...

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
    ) -> bool: ...

    def get_premium_purchase_by_charge(self, charge_id: str) -> Any | None: ...

    def get_premium_purchase_by_id(self, purchase_id: int) -> Any | None: ...

    def list_premium_purchases_for_user(
        self,
        user_id: int,
        *,
        paid_after_unix: int | None = None,
        exclude_user_refund: bool = True,
    ) -> list[Any]: ...

    def set_premium_purchase_user_refund(
        self, charge_id: str, *, user_refund: bool = True
    ) -> bool: ...

    def get_premium_refund_surcharge(self, user_id: int) -> dict[str, int]: ...

    def set_premium_refund_surcharge(
        self, user_id: int, surcharge: dict[str, int]
    ) -> None: ...

    def set_premium_pay_attribution(
        self, user_id: int, source: str, feature: str = ""
    ) -> None: ...

    def get_premium_pay_attribution(self, user_id: int) -> dict[str, str] | None: ...

    def clear_premium_pay_attribution(self, user_id: int) -> None: ...

    def list_undigested_premium_purchases(self) -> list[Any]: ...

    def mark_premium_purchases_digested(self, purchase_ids: list[int]) -> int: ...

    def list_active_trial_users(self, *, now_unix: int | None = None) -> list[tuple[int, int]]: ...

    def list_expired_trial_users(self, *, now_unix: int | None = None) -> list[tuple[int, int]]: ...

    def set_referred_by(self, user_id: int, referrer_id: int) -> bool: ...

    def get_referred_by(self, user_id: int) -> int | None: ...

    def add_referral_credit(
        self,
        *,
        referrer_id: int,
        invitee_id: int,
        charge_id: str,
        stars_paid: int,
        commission_stars: int,
    ) -> bool: ...

    def get_referral_stats(self, user_id: int) -> ReferralStats: ...

    def request_referral_withdrawal(self, user_id: int, amount: int) -> int | None: ...

    def get_referral_withdrawal(self, withdrawal_id: int) -> ReferralWithdrawal | None: ...

    def list_referral_withdrawals(
        self, user_id: int, *, limit: int = 20
    ) -> list[ReferralWithdrawal]: ...

    def list_pending_referral_withdrawals(self) -> list[ReferralWithdrawal]: ...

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
    ) -> None: ...

    def set_alert_history_vod_id(self, history_id: int, vod_id: str) -> None: ...

    def set_alert_history_viewed(
        self, owner_id: int, history_id: int, *, viewed: bool
    ) -> bool: ...

    def set_alert_history_viewed_below(
        self, owner_id: int, history_id: int, *, viewed: bool = True
    ) -> int: ...

    def list_alert_history(
        self,
        owner_id: int,
        *,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[AlertHistoryEntry]: ...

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
    ) -> None: ...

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
    ) -> None: ...

    def list_alert_delivery_log(
        self,
        *,
        owner_id: int | None = None,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[AlertDeliveryLogEntry]: ...

    def resolve_referral_withdrawal(
        self, withdrawal_id: int, status: str
    ) -> ReferralWithdrawal | None: ...

    def set_bot_blocked(self, user_id: int, blocked: bool) -> None: ...

    def is_bot_blocked(self, user_id: int) -> bool: ...

    def get_bot_blocked_at(self, user_id: int) -> int | None: ...

    def set_bot_blocked_at(self, user_id: int, blocked_at_unix: int) -> None: ...

    def set_welcome_demo_due_at(self, user_id: int, due_at_unix: int | None) -> None: ...

    def get_welcome_demo_due_at(self, user_id: int) -> int | None: ...

    def clear_welcome_demo_due_at(self, user_id: int) -> None: ...

    def list_due_welcome_demo_offers(
        self, *, now_unix: int | None = None, limit: int = 100
    ) -> list[int]: ...

    def try_claim_engagement_nudge_day(
        self, user_id: int, *, day: str | None = None
    ) -> bool: ...

    def schedule_wizard_draft_remind_once(
        self, user_id: int, due_at_unix: int
    ) -> bool: ...

    def get_wizard_draft_remind_due_at(self, user_id: int) -> int | None: ...

    def claim_due_wizard_draft_reminds(
        self, *, now_unix: int | None = None, limit: int = 100
    ) -> list[int]: ...

    def list_blocked_user_ids(self) -> list[int]: ...

    def delete_user_data(self, user_id: int) -> bool: ...

    def purge_expired_blocked_users(
        self, *, now_unix: int | None = None, retention_days: int | None = None
    ) -> int: ...

    def purge_inactive_users(
        self,
        *,
        now_unix: int | None = None,
        retention_days: int | None = None,
        keep_user_ids: frozenset[int] | set[int] | None = None,
    ) -> int: ...

    def set_chat_unreachable(self, chat_id: int, unreachable: bool) -> None: ...

    def is_chat_unreachable(self, chat_id: int) -> bool: ...

    def save_manual_alert_request(
        self,
        owner_id: int,
        sub_id: int,
        alert_type: str,
        is_test: bool = False,
        event_key: str = "",
        stream_snapshot: str = "",
    ) -> bool: ...

    def get_manual_alert_request(self, owner_id: int) -> dict | None: ...

    def clear_manual_alert_request(self, owner_id: int) -> None: ...

    def save_manual_alert_text(
        self,
        sub_id: int,
        owner_id: int,
        text: str,
        stream_id: str = "",
    ) -> None: ...

    def pause_delivery_for_chat(self, chat_id: int) -> int: ...

    def pause_delivery_for_subscription(self, sub_id: int) -> bool: ...

    def get_enabled_subscriptions_by_chat_id(
        self, chat_id: int
    ) -> list[Subscription]: ...

    def list_delivery_paused_for_chat(self, chat_id: int) -> list[Subscription]: ...

    def clear_delivery_paused(self, sub_id: int, *, enabled: bool) -> None: ...

    def get_notify_user_ids(self) -> list[int]: ...

    def get_bot_update_recipients(self) -> list[int]: ...

    def get_availability_recipients(self) -> list[int]: ...

    def get_other_recipients(self) -> list[int]: ...

    def get_promo_recipients(self) -> list[int]: ...

    def get_receive_bot_updates(self, user_id: int) -> bool: ...

    def set_receive_bot_updates(self, user_id: int, enabled: bool) -> None: ...

    def get_receive_availability_updates(self, user_id: int) -> bool: ...

    def set_receive_availability_updates(self, user_id: int, enabled: bool) -> None: ...

    def get_receive_other_updates(self, user_id: int) -> bool: ...

    def set_receive_other_updates(self, user_id: int, enabled: bool) -> None: ...

    def get_receive_promo_updates(self, user_id: int) -> bool: ...

    def set_receive_promo_updates(self, user_id: int, enabled: bool) -> None: ...

    def get_receive_sync_updates(self, user_id: int) -> bool: ...

    def set_receive_sync_updates(self, user_id: int, enabled: bool) -> None: ...

    def get_receive_beta_updates(self, user_id: int) -> bool: ...

    def set_receive_beta_updates(self, user_id: int, enabled: bool) -> None: ...

    def get_beta_update_recipients(self) -> list[int]: ...

    def get_notifications_paused_until(self, user_id: int) -> int: ...

    def set_notifications_paused_until(self, user_id: int, until_ts: int) -> None: ...

    def mark_template_typo_notice_sent(self, user_id: int) -> bool: ...

    def mark_topics_intro_sent(self, user_id: int) -> bool: ...

    def set_topics_intro_sent(self, user_id: int, sent: bool) -> None: ...

    def get_global_ignore_keywords(self, user_id: int) -> str: ...

    def set_global_ignore_keywords(self, user_id: int, keywords: str) -> None: ...

    def get_stream_alert_defaults(self, user_id: int) -> dict[str, Any]: ...

    def set_stream_alert_defaults(self, user_id: int, defaults: dict[str, Any]) -> None: ...

    def resync_bound_stream_alert_defaults(self, user_id: int) -> int: ...

    def get_global_ignore_igdb(self, user_id: int) -> list[dict[str, Any]]: ...

    def set_global_ignore_igdb(
        self, user_id: int, entries: list[dict[str, Any]]
    ) -> None: ...

    def get_advanced_mode_setting(self, user_id: int) -> bool | None: ...

    def set_advanced_mode_setting(self, user_id: int, enabled: bool) -> None: ...

    def is_message_draft_enabled(self, user_id: int) -> bool: ...

    def set_message_draft_enabled(self, user_id: int, enabled: bool) -> None: ...

    def get_knockads_last_ad_at(self, user_id: int) -> int: ...

    def mark_knockads_ad_sent(self, user_id: int, sent_at: int | None = None) -> None: ...

    def list_knockads_daily_candidates(
        self,
        *,
        day_start_unix: int,
        min_interaction_unix: int,
        limit: int = 150,
    ) -> list[int]: ...

    def ensure_knockads_creative(
        self, fingerprint: str, payload: str
    ) -> dict[str, Any]: ...

    def get_knockads_creative(self, creative_id: int) -> dict[str, Any] | None: ...

    def mark_knockads_creative_notified(
        self, creative_id: int, notified_at: int | None = None
    ) -> None: ...

    def decide_knockads_creative(
        self, creative_id: int, status: str, decided_by: int
    ) -> str | None: ...

    def is_topics_enabled(self, user_id: int) -> bool: ...

    def set_topics_enabled(self, user_id: int, enabled: bool) -> None: ...

    def is_premium_label_enabled(self, user_id: int) -> bool: ...

    def set_premium_label_enabled(self, user_id: int, enabled: bool) -> None: ...

    def list_users_with_premium_label_enabled(self) -> list[int]: ...

    def get_user_topic_thread(self, user_id: int, topic_key: str) -> int | None: ...

    def set_user_topic_thread(
        self, user_id: int, topic_key: str, message_thread_id: int
    ) -> None: ...

    def clear_user_topic_thread(self, user_id: int, topic_key: str) -> None: ...

    def clear_user_topic_threads(self, user_id: int) -> None: ...

    def note_dm_topic_user_message(
        self,
        chat_id: int,
        thread_id: int,
        message_id: int,
        *,
        cap: int = 40,
    ) -> None: ...

    def list_dm_topic_user_messages(
        self, chat_id: int, thread_id: int
    ) -> list[int]: ...

    def remove_dm_topic_user_message(
        self, chat_id: int, thread_id: int, message_id: int
    ) -> None: ...

    def list_due_dm_topic_user_messages(
        self, older_than: datetime
    ) -> list[tuple[int, int, int]]: ...

    def clear_dm_topic_user_messages(self) -> None: ...

    def get_streamer_topic(
        self, user_id: int, twitch_user_id: str
    ) -> dict | None: ...

    def list_streamer_topics(self, user_id: int) -> list[dict]: ...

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
    ) -> None: ...

    def set_streamer_topic_enabled(
        self, user_id: int, twitch_user_id: str, enabled: bool
    ) -> None: ...

    def clear_streamer_topic_thread(
        self, user_id: int, twitch_user_id: str
    ) -> None: ...

    def delete_streamer_topic(self, user_id: int, twitch_user_id: str) -> None: ...

    def count_enabled_streamer_topics(self, user_id: int) -> int: ...

    def owner_has_advanced_subscription_options(self, owner_id: int) -> bool: ...

    def get_saved_schedule(self, user_id: int) -> tuple[int | None, int | None]: ...

    def set_saved_schedule(self, user_id: int, hour: int, minute: int) -> None: ...

    def get_schedule_utc_offset_minutes(self, user_id: int) -> int | None: ...

    def set_schedule_utc_offset_minutes(self, user_id: int, offset_minutes: int) -> None: ...

    def set_vacation_auto_exit_at(self, user_id: int, exit_at: str | None) -> None: ...

    def get_vacation_auto_exit_at(self, user_id: int) -> str | None: ...

    def set_vacation_ends_at(self, user_id: int, ends_at: str | None) -> None: ...

    def get_vacation_ends_at(self, user_id: int) -> str | None: ...

    def set_schedule_twitch_user_id(self, user_id: int, twitch_user_id: str | None) -> None: ...

    def get_schedule_twitch_user_id(self, user_id: int) -> str: ...

    def get_due_vacation_auto_exits(self, now_iso: str) -> list[int]: ...

    def has_any_vacation_auto_exit(self) -> bool: ...

    def set_deferred_schedule_publish(
        self, user_id: int, payload: dict, at_iso: str
    ) -> None: ...

    def clear_deferred_schedule_publish(self, user_id: int) -> None: ...

    def get_deferred_schedule_publish(
        self, user_id: int
    ) -> tuple[dict, str] | None: ...

    def list_deferred_schedule_publishes(self) -> list[tuple[int, str]]: ...

    def get_due_deferred_schedule_publishes(
        self, now_iso: str
    ) -> list[tuple[int, dict]]: ...

    def has_any_deferred_schedule_publish(self) -> bool: ...

    def get_schedule_utc_offsets_for_users(
        self, user_ids: list[int]
    ) -> dict[int, int | None]: ...

    def record_broadcast_offset_sent(
        self, broadcast_id: int, utc_offset_minutes: int, sent: int
    ) -> None: ...

    def get_broadcast_sent_offsets(self, broadcast_id: int) -> set[int]: ...

    def reset_broadcast_send_progress(self, broadcast_id: int) -> None: ...

    def get_broadcast_sent_count(self, broadcast_id: int) -> int: ...

    def get_watch_prefs(self, user_id: int) -> WatchPrefs | None: ...

    def set_watch_prefs(self, user_id: int, prefs: WatchPrefs) -> None: ...

    def clear_watch_prefs(self, user_id: int) -> None: ...

    def get_watch_filters(self, user_id: int) -> list[WatchFilter]: ...

    def set_watch_filters(self, user_id: int, filters: list[WatchFilter]) -> None: ...

    def add_watch_filter(
        self, user_id: int, prefs: WatchPrefs, *, name: str | None = None
    ) -> WatchFilter: ...

    def delete_watch_filter(self, user_id: int, filter_id: str) -> bool: ...

    def count_enabled_subscriptions(self, owner_id: int, *, demo: bool = False) -> int: ...

    def delete_demo_subscriptions(self, owner_id: int) -> int: ...

    def delete_whisper_alert(self, owner_id: int) -> None: ...

    def delete_chat_auth(self, owner_id: int) -> None: ...

    def get_premium_status(self, user_id: int) -> Any: ...

    def set_premium_stars(
        self,
        user_id: int,
        *,
        charge_id: str,
        until_unix: int,
        canceled: bool,
        touch_paid_at: bool = True,
    ) -> None: ...

    def set_premium_stars_canceled(self, user_id: int, canceled: bool) -> None: ...

    def set_premium_permanent(self, user_id: int, permanent: bool) -> None: ...

    def clear_premium(self, user_id: int) -> None: ...

    def set_premium_trial(
        self, user_id: int, *, until_unix: int, used: bool = True
    ) -> None: ...

    def expire_premium_trial(self, user_id: int) -> int: ...

    def extend_premium_features(
        self,
        user_id: int,
        feature_ids: list[str],
        *,
        until_unix: int,
        charge_id: str = "",
    ) -> None: ...

    def clear_premium_feature(self, user_id: int, feature_id: str) -> None: ...

    def set_premium_feature_canceled(self, user_id: int, feature_id: str) -> None: ...

    def set_premium_twitch(
        self,
        user_id: int,
        *,
        active: bool,
        twitch_user_id: str | None = None,
        refresh_token: str | None = None,
    ) -> None: ...

    def set_premium_twitch_refresh(self, user_id: int, refresh_token: str) -> None: ...

    def get_premium_twitch_refresh(self, user_id: int) -> str | None: ...

    def set_premium_twitch_needs_reauth(self, user_id: int, needs: bool) -> None: ...

    def get_premium_twitch_needs_reauth(self, user_id: int) -> bool: ...

    def get_premium_twitch_grace_until(self, user_id: int) -> int: ...

    def set_premium_twitch_grace_until(self, user_id: int, until_unix: int) -> None: ...

    def get_premium_stars_grace_until(self, user_id: int) -> int: ...

    def set_premium_stars_grace_until(self, user_id: int, until_unix: int) -> None: ...

    def get_premium_stars_pay_reminded_until(self, user_id: int) -> int: ...

    def set_premium_stars_pay_reminded_until(self, user_id: int, until_unix: int) -> None: ...

    def get_premium_feat_pay_reminded(self, user_id: int) -> dict[str, int]: ...

    def set_premium_feat_pay_reminded(
        self, user_id: int, reminded: dict[str, int]
    ) -> None: ...

    def get_premium_trial_offer_sent(self, user_id: int) -> bool: ...

    def set_premium_trial_offer_sent(self, user_id: int, sent: bool = True) -> None: ...

    def set_premium_pay_started(
        self, user_id: int, *, kind: str, at_unix: int
    ) -> None: ...

    def clear_premium_pay_started(self, user_id: int) -> None: ...

    def claim_premium_pay_abandon_reminders(
        self, *, now_unix: int | None = None, after_seconds: int = 86400
    ) -> list[tuple[int, str]]: ...

    def list_users_with_premium_features(self) -> list[tuple[int, str]]: ...

    def list_channel_pay_reminder_candidates(
        self, *, now_unix: int | None = None, within_seconds: int = 86400
    ) -> list[tuple[int, str, str, int, bool]]: ...

    def set_premium_channel_pay_reminded_until(
        self, twitch_user_id: str, until_unix: int
    ) -> None: ...

    def list_stars_pay_reminder_candidates(
        self, *, now_unix: int | None = None, within_seconds: int = 86400
    ) -> list[tuple[int, int]]: ...

    def list_expired_stars_user_ids(self, *, now_unix: int | None = None) -> list[int]: ...

    def list_premium_twitch_user_ids(self) -> list[int]: ...

    def add_scheduled_broadcast(
        self,
        msg_type: str,
        text: str,
        scheduled_at: str,
        created_by: int,
        recipient_ids: str = "",
        *,
        pin_message: bool = False,
    ) -> int: ...

    def get_pending_scheduled_broadcasts(self) -> list[ScheduledBroadcast]: ...

    def get_unsent_scheduled_broadcasts(self) -> list[ScheduledBroadcast]: ...

    def get_scheduled_broadcast(self, broadcast_id: int) -> ScheduledBroadcast | None: ...

    def update_scheduled_broadcast(self, broadcast_id: int, **fields: object) -> bool: ...

    def delete_scheduled_broadcast(self, broadcast_id: int) -> bool: ...

    def mark_scheduled_broadcast_sent(self, broadcast_id: int) -> None: ...

    def get_sent_broadcasts(self, *, retention_days: int = 30) -> list[ScheduledBroadcast]: ...

    def purge_old_sent_broadcasts(self, *, retention_days: int = 30) -> int: ...

    def purge_stale_log_tables(self) -> dict[str, int]:
        """Delete aged rows from append-only / log-like tables. Returns {table: deleted}."""
        ...

    def add_broadcast_delivery(
        self, broadcast_id: int, user_id: int, message_id: int
    ) -> None: ...

    def get_broadcast_deliveries(self, broadcast_id: int) -> list[tuple[int, int]]: ...

    def get_broadcast_feedback_vote(
        self, broadcast_id: int, user_id: int
    ) -> int | None: ...

    def set_broadcast_feedback(
        self, broadcast_id: int, user_id: int, vote: int
    ) -> bool: ...

    def clear_broadcast_feedback(self, broadcast_id: int, user_id: int) -> None: ...

    def get_broadcast_feedback_counts(self, broadcast_id: int) -> tuple[int, int]: ...

    def get_bot_stats(self) -> BotStats: ...

    def upsert_twitch_sync(
        self,
        owner_id: int,
        twitch_user_id: str,
        refresh_token: str,
        period_days: int,
        next_sync_at: str,
        last_sync_at: str | None = None,
    ) -> None: ...

    def get_twitch_sync(self, owner_id: int) -> TwitchSync | None: ...

    def delete_twitch_sync(self, owner_id: int) -> bool: ...

    def set_twitch_sync_period(
        self, owner_id: int, period_days: int, next_sync_at: str
    ) -> bool: ...

    def update_twitch_sync_tokens(
        self,
        owner_id: int,
        refresh_token: str,
        *,
        last_sync_at: str,
        next_sync_at: str,
    ) -> None: ...

    def get_due_twitch_syncs(self, now_iso: str) -> list[TwitchSync]: ...

    def has_any_periodic_twitch_sync(self) -> bool: ...

    def set_twitch_sync_needs_reauth(self, owner_id: int, needs: bool) -> None: ...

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
    ) -> None: ...

    def get_steam_sync(self, owner_id: int) -> SteamSync | None: ...

    def delete_steam_sync(self, owner_id: int) -> bool: ...

    def set_steam_sync_period(
        self, owner_id: int, period_days: int, next_sync_at: str
    ) -> bool: ...

    def touch_steam_sync(
        self,
        owner_id: int,
        *,
        last_sync_at: str,
        next_sync_at: str,
    ) -> None: ...

    def get_due_steam_syncs(self, now_iso: str) -> list[SteamSync]: ...

    def has_any_periodic_steam_sync(self) -> bool: ...

    def get_whisper_alert(self, owner_id: int) -> WhisperAlert | None: ...

    def get_whisper_alerts_by_twitch_user_id(
        self, twitch_user_id: str
    ) -> list[WhisperAlert]: ...

    def upsert_whisper_alert(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        eventsub_id: str = "",
    ) -> None: ...

    def set_whisper_alert_enabled(
        self,
        owner_id: int,
        enabled: bool,
        *,
        eventsub_id: str | None = None,
    ) -> None: ...

    def disable_whisper_alerts_for_twitch_user(self, twitch_user_id: str) -> list[int]: ...

    def get_collab_alert(self, owner_id: int) -> CollabAlert | None: ...

    def upsert_collab_alert(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        eventsub_id: str = "",
    ) -> None: ...

    def disable_collab_alerts_for_twitch_user(self, twitch_user_id: str) -> list[int]: ...

    def list_collab_subscriptions_for_host(
        self, twitch_user_id: str
    ) -> list[Subscription]: ...

    def claim_collab_guest_seen(self, session_id: str, guest_user_id: str) -> bool: ...

    def take_collab_paused_for_reauth(self, owner_id: int) -> CollabAlert | None: ...

    def get_follow_monitor(self, owner_id: int) -> FollowMonitor | None: ...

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
    ) -> None: ...

    def set_follow_monitor_enabled(self, owner_id: int, enabled: bool) -> None: ...

    def set_follow_monitor_notify(
        self,
        owner_id: int,
        *,
        notify_follow: bool | None = None,
        notify_unfollow: bool | None = None,
        notify_live: bool | None = None,
    ) -> None: ...

    def set_follow_monitor_eventsub_id(self, owner_id: int, eventsub_id: str) -> None: ...

    def get_follow_monitor_by_eventsub_id(
        self, eventsub_id: str
    ) -> FollowMonitor | None: ...

    def list_follow_monitors_live_eventsub(self) -> list[FollowMonitor]: ...

    def update_follow_monitor_sync(
        self,
        owner_id: int,
        *,
        last_sync_at: str,
        next_sync_at: str,
        refresh_token: str | None = None,
        baseline_done: bool = True,
        needs_reauth: bool = False,
    ) -> None: ...

    def set_follow_monitor_needs_reauth(self, owner_id: int, needs: bool) -> None: ...

    def fan_out_twitch_oauth_token(
        self,
        owner_id: int,
        *,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
    ) -> None: ...

    def revoke_user_twitch_oauth_tokens(self, owner_id: int) -> None:
        """Clear Twitch OAuth secrets; keep feature settings + follow history."""
        ...

    def revoke_user_donationalerts_oauth_tokens(self, owner_id: int) -> None:
        """Delete DonationAlerts OAuth for owner."""
        ...

    def revoke_user_oauth_tokens(self, owner_id: int) -> None:
        """Clear Twitch OAuth secrets + DonationAlerts auth for owner."""
        ...

    def list_owners_needing_twitch_reauth(self) -> list[int]:
        """Owners with needs_reauth on twitch_sync / follow_monitor / premium."""
        ...

    def mark_twitch_stores_needs_reauth(self, owner_id: int) -> None: ...

    def pause_for_twitch_reauth(self, owner_id: int) -> tuple[int, bool]:
        """Pause from_twitch_sync subs + enabled whispers. Returns (subs, whisper_paused)."""
        ...

    def list_subscriptions_paused_for_reauth(self, owner_id: int) -> list[Subscription]: ...

    def clear_subscription_paused_for_reauth(
        self, sub_id: int, owner_id: int, *, enabled: bool
    ) -> None: ...

    def take_whisper_paused_for_reauth(self, owner_id: int) -> WhisperAlert | None:
        """If whisper was paused for reauth, clear flag and return row (still disabled)."""
        ...

    def get_twitch_reauth_notified_at(self, owner_id: int) -> str | None: ...

    def set_twitch_reauth_notified_at(
        self, owner_id: int, notified_at: str | None
    ) -> None: ...

    def get_due_follow_monitors(self, now_iso: str) -> list[FollowMonitor]: ...

    def has_any_enabled_follow_monitor(self) -> bool: ...

    def get_channel_stats_track(self, owner_id: int) -> ChannelStatsTrack | None: ...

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
    ) -> None: ...

    def set_channel_stats_track_enabled(self, owner_id: int, enabled: bool) -> None: ...

    def list_enabled_channel_stats_tracks(self) -> list[ChannelStatsTrack]: ...

    def has_any_enabled_channel_stats(self) -> bool: ...

    def add_channel_stats_sample(
        self,
        owner_id: int,
        *,
        sampled_at: str,
        viewer_count: int,
        game_id: str = "",
        game_name: str = "",
        stream_id: str = "",
    ) -> None: ...

    def list_channel_stats_samples(
        self, owner_id: int, *, since_iso: str | None = None
    ) -> list[ChannelStatsSample]: ...

    def prune_channel_stats_samples(self, before_iso: str) -> int: ...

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
    ) -> None: ...

    def list_stream_category_marks(
        self, *, stream_id: str
    ) -> list[StreamCategoryMark]: ...

    def prune_stream_category_marks(self, before_iso: str) -> int: ...

    def add_vod_proxy_link(
        self,
        *,
        user_id: int,
        vod_id: str,
        title: str,
        token: str,
        created_at: int,
        expires_at: int,
    ) -> None: ...

    def list_active_vod_proxy_links(
        self, user_id: int, *, now: int
    ) -> list[VodProxyLink]: ...

    def upsert_max_user(
        self,
        max_user_id: int,
        *,
        username: str = "",
        lang: str = "",
        created_at: str | None = None,
    ) -> MaxUser: ...

    def get_max_user(self, max_user_id: int) -> MaxUser | None: ...

    def get_max_dm_destination(self, max_user_id: int) -> MaxDestination | None: ...

    def get_max_destination_by_public_id(self, public_id: str) -> MaxDestination | None: ...

    def get_max_destination_by_id(self, dest_id: int) -> MaxDestination | None: ...

    def get_max_destination_by_chat_id(self, chat_id: int) -> MaxDestination | None: ...

    def get_max_official_channel_chat_id(self) -> int | None: ...

    def set_max_official_channel_chat_id(
        self, chat_id: int, *, link: str = ""
    ) -> None: ...

    def list_max_destinations(
        self, max_user_id: int, *, enabled_only: bool = False
    ) -> list[MaxDestination]: ...

    def set_max_destination_enabled(self, dest_id: int, enabled: bool) -> bool: ...

    def consume_max_link_code(self, code: str, *, consumed_at: str | None = None) -> bool: ...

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
    ) -> MaxDestination: ...

    def create_max_link_code(
        self,
        *,
        code: str,
        max_user_id: int,
        dest_id: int,
        expires_at: str,
    ) -> MaxLinkCode: ...

    def get_max_link_code(self, code: str) -> MaxLinkCode | None: ...

    def mark_max_delivery_seen(self, delivery_id: str, dest_id: int) -> bool: ...

    def unmark_max_delivery_seen(self, delivery_id: str, dest_id: int) -> None: ...

    def has_max_delivery(self, delivery_id: str) -> bool: ...

    def list_follow_monitor_followers(
        self, owner_id: int, *, limit: int = 5000, offset: int = 0
    ) -> list[FollowMonitorFollower]: ...

    def count_follow_monitor_followers(self, owner_id: int) -> int: ...

    def replace_follow_monitor_followers(
        self,
        owner_id: int,
        followers: list[tuple[str, str, str, str]],
    ) -> None: ...

    def follow_monitor_has_follower(self, owner_id: int, twitch_user_id: str) -> bool: ...

    def add_follow_monitor_follower(
        self,
        owner_id: int,
        twitch_user_id: str,
        login: str,
        display_name: str,
        followed_at: str,
    ) -> bool: ...

    def list_follow_monitor_events(
        self,
        owner_id: int,
        *,
        event_type: str | None = None,
        since: str | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[FollowMonitorEvent]: ...

    def count_follow_monitor_events(
        self,
        owner_id: int,
        *,
        event_type: str | None = None,
        since: str | None = None,
    ) -> int: ...

    def add_follow_monitor_events(
        self,
        owner_id: int,
        events: list[tuple[str, str, str, str]],
        *,
        detected_at: str,
    ) -> None: ...

    def search_follow_monitor(
        self, owner_id: int, query: str, *, limit: int = 50
    ) -> list[dict[str, str]]: ...

    def get_chat_auth(self, owner_id: int) -> ChatAuth | None: ...

    def get_audio_watch(self, owner_id: int) -> AudioWatch | None: ...

    def get_audio_watch_by_pair_hash(self, pair_hash: str) -> AudioWatch | None: ...

    def ensure_audio_watch(self, owner_id: int) -> AudioWatch: ...

    def set_audio_watch_enabled(self, owner_id: int, enabled: bool) -> None: ...

    def set_audio_watch_dest(self, owner_id: int, dest: str) -> None: ...

    def set_audio_watch_pair(
        self, owner_id: int, *, pair_hash: str, pair_token: str
    ) -> None: ...

    def touch_audio_watch_agent(
        self, owner_id: int, *, seen_at: int, status: str
    ) -> None: ...

    def set_audio_watch_problem(self, owner_id: int, problem: str) -> None: ...

    def get_audio_watch_message_ids(self, owner_id: int) -> list[int]: ...

    def set_audio_watch_message_ids(self, owner_id: int, message_ids: list[int]) -> None: ...

    def upsert_chat_auth(
        self,
        owner_id: int,
        *,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
    ) -> None: ...

    def get_drops_auth(self, owner_id: int) -> DropsAuth | None: ...

    def upsert_drops_auth(
        self,
        owner_id: int,
        *,
        twitch_user_id: str,
        twitch_login: str,
        refresh_token: str,
        access_token: str = "",
        access_expires_at: int = 0,
    ) -> None: ...

    def set_drops_digest_enabled(self, owner_id: int, enabled: bool) -> None: ...

    def list_drops_digest_owner_ids(self) -> list[int]: ...

    def has_any_drops_work(self) -> bool: ...

    def update_drops_auth_refresh(self, owner_id: int, refresh_token: str) -> None: ...

    def update_drops_auth_access(
        self,
        owner_id: int,
        *,
        access_token: str,
        access_expires_at: int,
        refresh_token: str | None = None,
    ) -> None: ...

    def delete_drops_auth(self, owner_id: int) -> None: ...

    def get_giveaways_prefs(self, owner_id: int) -> GiveawaysPrefs | None: ...

    def upsert_giveaways_prefs(
        self,
        owner_id: int,
        *,
        stores: list[str],
        platforms: list[str],
        digest_enabled: bool | None = None,
        first_digest_sent: bool | None = None,
        last_digest_at: int | None = None,
        deal_cut_min: Any = ...,
    ) -> GiveawaysPrefs: ...

    def set_giveaways_digest_enabled(self, owner_id: int, enabled: bool) -> None: ...

    def list_giveaways_digest_owner_ids(self) -> list[int]: ...

    def has_any_giveaways_work(self) -> bool: ...

    def get_enabled_faceit_match_subscriptions(self) -> list[Subscription]: ...

    def get_faceit_prefs(self, owner_id: int) -> Any: ...

    def upsert_faceit_prefs(
        self,
        owner_id: int,
        *,
        game: str | None = None,
        digest_enabled: bool | None = None,
        notified_ids: list[str] | None = None,
        last_digest_at: int | None = None,
    ) -> Any: ...

    def list_faceit_digest_owner_ids(self) -> list[int]: ...

    def has_any_faceit_work(self) -> bool: ...

    def has_seen_giveaway(
        self, owner_id: int, source: str, external_id: str
    ) -> bool: ...

    def mark_giveaway_seen(
        self,
        owner_id: int,
        source: str,
        external_id: str,
        *,
        seen_at: int,
    ) -> None: ...

    def set_giveaways_last_digest(
        self, owner_id: int, entries: list[Any]
    ) -> None: ...

    def get_giveaways_last_digest(self, owner_id: int) -> list[Any]: ...

    def replace_giveaways_catalog(
        self, entries: list[Any]
    ) -> None: ...

    def list_giveaways_catalog(self) -> list[Any]: ...

    def giveaways_catalog_refreshed_at(self) -> int: ...

    def get_donationalerts_auth(self, owner_id: int) -> DonationAlertsAuth | None: ...

    def upsert_donationalerts_auth(
        self,
        owner_id: int,
        *,
        da_user_id: str,
        da_code: str,
        refresh_token: str,
        access_token: str = "",
        access_expires_at: int = 0,
    ) -> None: ...

    def update_donationalerts_auth_tokens(
        self,
        owner_id: int,
        *,
        refresh_token: str | None = None,
        access_token: str | None = None,
        access_expires_at: int | None = None,
    ) -> None: ...

    def delete_donationalerts_auth(self, owner_id: int) -> None: ...

    def has_seen_drop_campaign(
        self, owner_id: int, campaign_id: str, subscription_id: int
    ) -> bool: ...

    def mark_drop_campaign_seen(
        self,
        owner_id: int,
        campaign_id: str,
        subscription_id: int,
        *,
        first_seen_at: str,
    ) -> None: ...

    def has_seen_drop_claim(self, owner_id: int, drop_id: str) -> bool: ...

    def mark_drop_claim_seen(
        self, owner_id: int, drop_id: str, *, first_seen_at: str
    ) -> None: ...

    def has_seen_drop_stream(
        self, owner_id: int, subscription_id: int, stream_id: str
    ) -> bool: ...

    def mark_drop_stream_seen(
        self,
        owner_id: int,
        subscription_id: int,
        stream_id: str,
        *,
        first_seen_at: str,
    ) -> None: ...

    def get_drop_stream_alert_at(
        self, owner_id: int, subscription_id: int
    ) -> str | None: ...

    def mark_drop_stream_alert(
        self, owner_id: int, subscription_id: int, *, at: str
    ) -> None: ...

    def get_chat_send_count(self, owner_id: int, day: str) -> int: ...

    def increment_chat_send_count(self, owner_id: int, day: str) -> int: ...

    def delete_synced_subscriptions_missing(
        self, owner_id: int, keep_twitch_user_ids: set[str], *, to_cart: bool = True
    ) -> list[str]: ...

    def get_unfollowed_manual_alert_streamers(
        self,
        owner_id: int,
        keep_twitch_user_ids: set[str],
        *,
        is_demo: bool = False,
    ) -> list[dict[str, str]]: ...

    def delete_subscriptions_for_twitch_users(
        self,
        owner_id: int,
        twitch_user_ids: set[str],
        *,
        is_demo: bool = False,
        to_cart: bool = True,
    ) -> int: ...

    def beta_enrollment_explicit(self, user_id: int, feature_id: str) -> bool | None: ...

    def set_beta_enrollment(
        self, user_id: int, feature_id: str, enrolled: bool
    ) -> None: ...

    def clear_beta_enrollment(self, user_id: int, feature_id: str) -> None: ...

    def list_beta_enrolled_user_ids(self, feature_ids: list[str]) -> list[int]: ...

    def user_has_beta_enrollment(self, user_id: int) -> bool: ...

    def has_any_igdb_ignore_users(self) -> bool: ...

    def has_any_game_cover_subs(self) -> bool: ...

    def igdb_table_count(self, table: str) -> int: ...

    def igdb_replace_rows(
        self, table: str, columns: tuple[str, ...], row_batches
    ) -> int:
        """Merge dump batches (upsert + delete missing). Returns final row count."""
        ...

    def igdb_set_dump_state(
        self, endpoint: str, dump_updated_at: int, row_count: int
    ) -> None: ...

    def igdb_get_dump_state(self, endpoint: str) -> dict[str, int] | None: ...

    def get_stream_poll_snapshot(self) -> dict[str, Any] | None: ...

    def set_stream_poll_snapshot(self, payload: dict[str, Any]) -> None: ...

    def get_schedule_day_snapshot(
        self, twitch_user_id: str
    ) -> dict[str, list[dict[str, str]]] | None: ...

    def set_schedule_day_snapshot(
        self, twitch_user_id: str, days: dict[str, list[dict[str, str]]]
    ) -> None: ...

    def mark_schedule_cancel_notified(self, sub_id: int, day: str) -> None: ...

    def igdb_search_by_name(
        self, table: str, query: str, *, limit: int = 5
    ) -> list[dict[str, Any]]: ...

    def igdb_game_meta_for_twitch(self, twitch_uid: str) -> dict[str, Any] | None: ...

    def igdb_random_twitch_games(self, n: int = 5) -> list[dict[str, Any]]: ...

    def igdb_recent_twitch_games(
        self, n: int = 5, *, window: int = 50
    ) -> list[dict[str, Any]]: ...

    def igdb_top_twitch_games(self, n: int = 5) -> list[dict[str, Any]]: ...

    def igdb_cover_image_id_for_twitch(self, twitch_uid: str) -> str | None: ...

    def igdb_summary_for_twitch(self, twitch_uid: str) -> str | None: ...

    def get_igdb_summary_translation(
        self, source_hash: str, lang: str
    ) -> str | None: ...

    def set_igdb_summary_translation(
        self, source_hash: str, lang: str, translated: str
    ) -> None: ...

    def get_ai_game_cover(self, twitch_game_id: str) -> dict[str, Any] | None: ...

    def upsert_ai_game_cover(
        self,
        twitch_game_id: str,
        *,
        game_name: str,
        image_bytes: bytes,
        content_type: str,
        model: str,
    ) -> None: ...

    def igdb_store_links_for_twitch(
        self, twitch_uid: str
    ) -> dict[str, str | None]: ...

    def igdb_steam_app_id_for_game(self, game_id: int) -> str | None: ...

    def igdb_game_id_for_steam_app(self, steam_app_id: str | int) -> int | None: ...

    def igdb_search_games_by_name(
        self, query: str, *, limit: int = 5
    ) -> list[dict[str, Any]]: ...

    def igdb_upsert_api_games(self, games: list[dict[str, Any]]) -> None: ...

    def igdb_upsert_api_release_dates(
        self, rows: list[dict[str, Any]]
    ) -> None: ...

    def igdb_twitch_uids_for_game(self, game_id: int) -> list[str]:
        """Twitch category ids; editions without a map use version_parent."""
        ...

    def igdb_company_labels_for_games(
        self, game_ids: list[int]
    ) -> dict[int, str]: ...

    def igdb_publisher_developer_names(
        self, game_id: int
    ) -> tuple[str, str]: ...

    def igdb_genre_names_for_game(self, game_id: int) -> list[str]: ...

    def igdb_company_labels_for_twitch_uids(
        self, twitch_uids: list[str]
    ) -> dict[str, str]: ...

    def igdb_game_by_id(self, game_id: int) -> dict[str, Any] | None: ...

    def igdb_cover_image_id_for_game(self, game_id: int) -> str | None: ...

    def igdb_release_dates_for_game(self, game_id: int) -> list[dict[str, Any]]: ...

    def igdb_platforms_for_game(self, game_id: int) -> list[dict[str, Any]]: ...

    def ensure_beta_announce_baseline(self, feature_ids: list[str]) -> None: ...

    def list_announced_beta_feature_ids(self) -> list[str]: ...

    def mark_beta_feature_announced(self, feature_id: str) -> None: ...

    def is_premium_channel_login(self, login: str) -> bool: ...

    def list_premium_channel_logins(self) -> list[str]: ...

    def list_premium_channels(self) -> list[PremiumChannel]: ...

    def list_premium_channels_for_owner(self, owner_telegram_id: int) -> list[PremiumChannel]: ...

    def get_premium_channel(self, twitch_user_id: str) -> PremiumChannel | None: ...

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
    ) -> None: ...

    def set_premium_channel_canceled(self, twitch_user_id: str, canceled: bool) -> None: ...

    def get_premium_channel_by_charge(self, charge_id: str) -> PremiumChannel | None: ...

    def delete_premium_channel_by_charge(self, charge_id: str) -> bool: ...

    def upsert_streamer_telegram_link(
        self,
        *,
        twitch_login: str,
        url: str,
        source: str,
        chat_id: int | None = None,
    ) -> None: ...

    def list_streamer_telegram_urls(
        self, twitch_login: str, *, source: str | None = None
    ) -> list[str]: ...

    def replace_curated_streamer_telegram_links(
        self, twitch_login: str, urls: list[str]
    ) -> None: ...

    def get_hide_streamer_telegram_all(self, user_id: int) -> bool: ...

    def set_hide_streamer_telegram_all(self, user_id: int, hidden: bool) -> None: ...

    def is_streamer_telegram_hidden_for(
        self, user_id: int, twitch_login: str
    ) -> bool: ...

    def set_streamer_telegram_hidden_for(
        self, user_id: int, twitch_login: str, hidden: bool
    ) -> None: ...

    def has_streamer_telegram_hides(self, user_id: int) -> bool: ...

    def clear_streamer_telegram_hides(self, user_id: int) -> int: ...

    def find_user_id_by_premium_charge(self, charge_id: str) -> int | None: ...

    def create_premium_gift(
        self,
        *,
        buyer_id: int,
        kind: str,
        charge_id: str,
        stars: int,
    ) -> PremiumGift: ...

    def get_premium_gift(self, token: str) -> PremiumGift | None: ...

    def find_premium_gift_by_charge(self, charge_id: str) -> PremiumGift | None: ...

    def update_premium_gift_customize(
        self,
        token: str,
        *,
        message: str | None = None,
        image_file_id: str | None = None,
    ) -> PremiumGift | None: ...

    def mark_premium_gift_ready(self, token: str) -> PremiumGift | None: ...

    def redeem_premium_gift(
        self, token: str, recipient_id: int, *, until_unix: int
    ) -> PremiumGift | None: ...

    def revoke_premium_gift_by_charge(self, charge_id: str) -> PremiumGift | None: ...

    def get_premium_promo_code(self, code: str) -> PremiumPromoCode | None: ...

    def list_active_premium_promo_codes(
        self, *, now: int | None = None
    ) -> list[PremiumPromoCode]: ...

    def has_premium_promo_redemption(self, code: str, user_id: int) -> bool: ...

    def redeem_premium_promo(
        self, code: str, user_id: int, *, charge_id: str = ""
    ) -> bool: ...

    def get_referral_credit_by_charge(
        self, charge_id: str
    ) -> ReferralCreditRef | None: ...

    def delete_referral_credit_by_charge(self, charge_id: str) -> bool: ...

    def ensure_alert_share_token(
        self,
        owner_id: int,
        source_sub_id: int,
        snapshot: dict[str, Any],
        *,
        purpose: str = "share",
    ) -> str: ...

    def get_alert_share_snapshot(self, token: str) -> dict[str, Any] | None: ...

    def upsert_pending_alert_job(
        self,
        job_name: str,
        *,
        kind: str,
        sub_id: int,
        due_at: str,
        payload: dict | None = None,
    ) -> None: ...

    def delete_pending_alert_job(self, job_name: str) -> bool: ...

    def has_pending_alert_job(self, job_name: str) -> bool: ...

    def list_pending_alert_jobs(self) -> list: ...

    def create_ai_clips_job(
        self, owner_id: int, *, vod_id: str, vod_title: str
    ) -> int | None: ...

    def update_ai_clips_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        peaks_json: str | None = None,
        clips_json: str | None = None,
        error: str | None = None,
        progress_pct: int | None = None,
    ) -> None: ...

    def get_ai_clips_job(self, job_id: int) -> AiClipsJob | None: ...

    def get_active_ai_clips_job(self, owner_id: int) -> AiClipsJob | None: ...

    def get_active_ai_clips_job_for_vod(
        self, owner_id: int, *, vod_id: str
    ) -> AiClipsJob | None: ...

    def list_active_ai_clips_jobs(self, owner_id: int) -> list: ...

    def get_done_ai_clips_job(
        self, owner_id: int, *, vod_id: str
    ) -> AiClipsJob | None: ...

    def list_resumable_ai_clips_jobs(self) -> list: ...

    def count_active_ai_clips_jobs(self, *, owner_id: int | None = None) -> int: ...

    def get_ai_clips_auto(self, owner_id: int) -> AiClipsAuto | None: ...

    def set_ai_clips_auto_enabled(
        self,
        owner_id: int,
        *,
        enabled: bool,
        twitch_user_id: str = "",
        last_vod_id: str = "",
    ) -> None: ...

    def update_ai_clips_auto_last_vod(
        self, owner_id: int, *, last_vod_id: str
    ) -> None: ...

    def list_enabled_ai_clips_auto(self) -> list[AiClipsAuto]: ...

    def create_clip_compilation_job(
        self, owner_id: int, *, period: str, token: str
    ) -> int: ...

    def update_clip_compilation_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        path: str | None = None,
        error: str | None = None,
        progress_pct: int | None = None,
        expires_at: str | None = None,
    ) -> None: ...

    def get_clip_compilation_job(self, job_id: int) -> ClipCompilationJob | None: ...

    def get_active_clip_compilation_job(
        self, owner_id: int
    ) -> ClipCompilationJob | None: ...

    def get_clip_compilation_by_token(
        self, token: str
    ) -> ClipCompilationJob | None: ...

    def list_resumable_clip_compilation_jobs(self) -> list: ...

    def list_expired_clip_compilation_jobs(
        self, *, now_iso: str | None = None
    ) -> list: ...

    def delete_clip_compilation_job(self, job_id: int) -> None: ...
