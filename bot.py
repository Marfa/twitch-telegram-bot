from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    MenuButtonCommands,
    MenuButtonWebApp,
    MessageOriginChannel,
    MessageOriginChat,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    TypeHandler,
    filters,
)

import premium as prem
import demo_mode
import analytics
import request_context
import beta as beta_features
import metrics
from db import (
    AlertHistoryEntry,
    BotStats,
    Database,
    Subscription,
    TwitchSync,
    WATCH_MAX_FILTERS,
    WatchPrefs,
    dump_category_watch_prefs,
    is_category_watch_sub,
    is_on_notify_cooldown,
    parse_category_watch_prefs,
    watch_filter_auto_name,
)
from i18n import (
    DEFAULT_LOCALE,
    SCHEDULE_TZ,
    SCHEDULE_TZ_NAME,
    SUPPORTED_LOCALES,
    admin_menu,
    admin_type_keyboard,
    admin_other_audience_keyboard,
    admin_wizard_menu,
    alert_type_keyboard,
    all_btn_texts,
    all_wizard_nav_buttons,
    broadcast_menu,
    btn,
    channel_dup_keyboard,
    default_utc_offset_minutes_for_locale,
    delete_old_keyboard,
    delivery_fail_notice_keyboard,
    dest_keyboard,
    dest_label,
    delay_keyboard,
    edit_bool_keyboard,
    edit_options_keyboard,
    edit_updated_keyboard,
    ignore_keywords_keyboard,
    ignored_words_keyboard,
    is_menu_button,
    whisper_alerts_keyboard,
    follow_monitor_keyboard,
    beta_mode_keyboard,
    image_position_keyboard,
    import_mode_keyboard,
    language_keyboard,
    link_preview_keyboard,
    main_menu,
    other_menu,
    advanced_options_intro_html,
    placeholders_link_html,
    partner_menu,
    premium_gate_keyboard,
    repeat_keyboard,
    schedule_keyboard,
    schedule_reminder_keyboard,
    schedule_live_add_keyboard,
    scheduled_edit_keyboard,
    scheduled_list_keyboard,
    settings_menu,
    stream_schedule_confirm_keyboard,
    stream_schedule_day_keyboard,
    stream_schedule_fix_day_keyboard,
    stream_schedule_occupied_keyboard,
    stream_schedule_duration_keyboard,
    stream_schedule_publish_keyboard,
    format_stream_schedule_prompt_date,
    format_stream_schedule_result,
    subscriptions_menu,
    sync_settings_keyboard,
    sync_unfollow_keyboard,
    withdrawal_actions_keyboard,
    sys_notifications_keyboard,
    t,
    template_strip_keyboard,
    template_typo_keyboard,
    watch_cats_nav_keyboard,
    watch_cats_pick_keyboard,
    watch_lang_keyboard,
    watch_suggest_keyboard,
    watch_tags_keyboard,
    watch_viewers_keyboard,
    wizard_menu,
)
from links import TelegramTopicLink, chat_ref_to_id, parse_telegram_topic_link
from twitch import (
    TwitchClient,
    fetch_twitch_status_summary,
    filter_streams_for_watch,
    find_placeholder_typos,
    is_dynamic_alert_image,
    is_ai_game_cover_image,
    is_game_cover_image,
    is_stream_preview_image,
    is_stream_video_preview_image,
    is_stream_file_video_preview_image,
    normalize_ignore_keywords,
    merge_ignore_keywords,
    normalize_watch_tags,
    pick_random_streams,
    preview_stream_title,
    render_template,
    should_ignore_stream,
    strip_code_around_links,
    template_has_link,
    twitch_status_fingerprint,
)
from translate import build_translations
from bot_helpers import (
    _BROADCAST_SEND_PAUSE,
    _btn_filter,
    _can_use_admin_tools,
    _edit_step_nav,
    _inline_btn_label,
    _is_admin,
    _is_link_preview_disabled,
    _menu,
    _pause_notifications_enabled,
    _pulse_reply_keyboard,
    _pulse_wizard_keyboard,
    _send_dm_html,
    _settings_kb,
    _split_telegram_text,
    _user_lang,
    _user_notifications_paused,
    _wizard,
    chat_context_properties,
    dm_only_conv_entry,
    GROUP_DM_ONLY_COMMANDS,
    group_setup_menu_filter,
    GROUP_SETUP_CALLBACK_PATTERN,
    is_private_chat,
    handle_group_setup_rejection,
    message_text_for_template,
    reply_chat_id,
    reply_setup_private_only,
    retire_setup_card,
    retire_setup_ui,
    send_reply_keyboard_menu,
    wrap_setup_conversation,
    install_setup_ui_tracking,
)
from handlers.admin_stats import admin_reload_locales, admin_show_stats, _format_stats
from handlers.admin_subscription_lookup import (
    admin_cancel_subscription_lookup,
    admin_more_subscription_lookup,
    admin_pick_subscription_lookup,
    admin_start_subscription_lookup,
    handle_admin_subscription_lookup,
)
from handlers.chat_team import (
    handle_chat_team_lookup,
    on_chat_team_callback,
    on_chat_team_new_subscription,
    open_chat_team_menu,
)
from handlers.alert_history import (
    _alert_history_item_url,
    _alert_history_nav_keyboard,
    _build_alert_history_chunks,
    _format_alert_history_block,
    _format_vod_timestamp,
    _twitch_vod_url,
    _vod_id_from_videos,
    _vod_offset_seconds,
    handle_alert_history_start_arg,
    on_alert_history_menu,
    on_alert_history_more,
    on_alert_history_noop,
    on_alert_history_page,
    show_alert_history,
)
from handlers.monitoring import (
    TWITCH_STATUS_HOST,
    TWITCH_STATUS_PAGE_URL,
    _format_twitch_status_message,
    _is_http_timeout,
    _is_stale_callback_query,
    _is_transient_network_error,
    _is_unchanged_message_edit,
    _load_posthog_seen_report_ids,
    _save_posthog_seen_report_ids,
    _seconds_until_next_daily_stats,
    _seconds_until_next_premium_digest,
    _seconds_until_next_weekly_report,
    check_twitch_status,
    check_cursor_status,
    daily_bot_stats_snapshot,
    daily_premium_purchases_report,
    grant_and_announce_lucky_nth,
    monthly_lucky_premium,
    monthly_new_users_report,
    notify_admins_hostkey_login,
    notify_admins_max_comment,
    notify_admins_posthog_issue,
    poll_posthog_inbox_reports,
    weekly_new_users_report,
)
from handlers.partner import (
    admin_show_withdrawals,
    on_menu_partner,
    on_referral_withdrawal_action,
    open_partner_menu,
    partner_request_withdraw,
    partner_show_link,
    partner_show_stats,
    partner_show_withdrawals,
)
from handlers.post_edits import track_post_edit

from handlers.broadcast import (
    _broadcast_job_name,
    _broadcast_type_label,
    _cancel_broadcast_job,
    _claim_broadcast_send,
    _clear_main_conversation,
    _dump_broadcast_recipient_ids,
    _format_scheduled_at_label,
    _go_sb_edit_text_prompt,
    _go_sb_edit_time_prompt,
    _parse_broadcast_recipient_ids,
    _parse_sb_edit_f_id,
    _release_broadcast_send,
    _report_broadcast_done,
    _restore_broadcast_jobs,
    _run_scheduled_broadcast,
    _schedule_broadcast_job,
    _schedule_to_utc_iso,
    _scheduled_text_preview,
    _send_admin_broadcast,
    _utc_iso_to_schedule,
    admin_audience_callback,
    admin_broadcast_start,
    admin_receive_ids,
    admin_receive_text,
    admin_sb_schedule_callback,
    admin_schedule_callback,
    admin_scheduled_list,
    admin_sent_list,
    admin_select_type,
    on_broadcast_feedback,
    on_dm_main_menu,
    on_menu_broadcast,
    on_sb_delete,
    on_sb_edit_pick,
    on_sb_edit_text_click,
    on_sb_edit_time_click,
    on_sb_sched_callback,
    open_broadcast_menu,
    process_scheduled_broadcasts,
    purge_old_broadcasts,
    refresh_broadcast_feedback_keyboards,
    receive_sb_edit_text,
)
from handlers.notifications import (
    LIVE_GAME_RECHECK_SECONDS,
    _WATCH_CATEGORY_NOTIFY_CAP,
    _check_category_watch_alerts,
    check_category_watch_digest,
    on_category_watch_digest_more,
    _parse_category_watch_live_ids,
    _parse_segment_start,
    _send_delayed_category_notification,
    _send_delayed_end_notification,
    _send_delayed_notification,
    apply_stream_poll_snapshot,
    category_change_events,
    check_schedule_reminders,
    check_streams,
    end_cover_stream,
    live_transitions,
    needs_live_game_recheck,
    probe_telegram_circuit,
)
from handlers.when_stream import (
    DAY_SCHEDULE_TEXT_RE,
    WEEK_SCHEDULE_TEXT_RE,
    WHEN_STREAM_TEXT_RE,
    day_schedule_command,
    ensure_group_schedule_ephemeral_commands,
    on_schedule_query_callback,
    week_schedule_command,
    when_stream_command,
)
from handlers.stream_schedule import (
    _SCHEDULE_DEFAULT_DURATION_MIN,
    _SCHEDULE_FIX_DAY_BETA_ID,
    _STREAM_TIME_PATTERN,
    _advance_stream_schedule_day,
    _complete_schedule_publish,
    _day_slots_view,
    _finish_stream_schedule,
    _init_stream_schedule,
    _next_week_dates,
    _occupied_slots_text,
    _owner_schedule_broadcaster_id,
    _parse_stream_time,
    _pending_schedule_preview,
    _pending_schedule_publishes,
    _prompt_stream_schedule_fix_game,
    _prompt_stream_schedule_game,
    _schedule_publish_error_text,
    _schedule_segment_game,
    _show_day_slots,
    _slots_on_local_day,
    _start_schedule_publish_auth,
    _stream_schedule_show_finish,
    schedule_save_token_callback,
    start_stream_schedule,
    stream_schedule_confirm_callback,
    stream_schedule_duration_callback,
    stream_schedule_finish_callback,
    stream_schedule_fix_add_callback,
    stream_schedule_fix_day_callback,
    stream_schedule_fix_delete_callback,
    stream_schedule_fix_edit_callback,
    stream_schedule_fix_game,
    stream_schedule_fix_slots_done_callback,
    stream_schedule_game,
    stream_schedule_mode_callback,
    stream_schedule_noop_callback,
    stream_schedule_publish_callback,
    stream_schedule_skip_callback,
    stream_schedule_tz,
    stream_schedule_tz_callback,
    stream_schedule_vacation_auto_callback,
    stream_schedule_vacation_callback,
    stream_schedule_vacation_manage_callback,
)

from handlers.settings import (
    _beta_mode_features_block,
    _enable_whisper_eventsub,
    _refresh_sys_notifications_menu,
    _send_whisper_oauth_prompt,
    _whisper_alerts_ready,
    complete_chat_oauth,
    complete_whisper_oauth,
    notify_whisper_received,
    on_beta_toggle,
    on_sys_availability_toggle,
    on_sys_beta_toggle,
    on_sys_other_toggle,
    on_sys_promo_toggle,
    on_sys_sync_toggle,
    on_sys_updates_toggle,
    on_whisper_alerts_toggle,
    on_whisper_eventsub_revoked,
    open_beta_mode_menu,
    open_other_menu,
    on_menu_other,
    on_menu_other_conv_entry,
    on_menu_settings,
    on_menu_bot_settings,
    on_menu_auth,
    open_auth_tokens_menu,
    on_auth_tokens_revoke_twitch,
    on_auth_tokens_revoke_donationalerts,
    open_bot_settings_menu,
    open_settings_menu,
    open_topics_support_menu,
    on_topics_delete_choice,
    on_topics_toggle,
    open_stream_chat,
    open_sys_notifications_menu,
    open_whisper_alerts_menu,
    receive_ignored_words,
    receive_ignored_words_cancel,
    receive_ignored_words_clear,
    receive_ignore_igdb_callback,
    receive_ignore_igdb_delete_callback,
    receive_ignore_igdb_text,
    start_ignore_igdb,
    start_ignore_igdb_delete,
    start_ignored_words,
    start_language_change,
    sync_stream_chat_menu_button,
    announce_new_beta_features,
)
from knockads import on_knockads_review, run_daily_knockads
from handlers.stream_defaults import (
    on_advopt_locked,
    on_defedit_callback,
    open_stream_defaults_editor,
)
from handlers.channel_stats import start_channel_stats
from handlers.follow_monitor import (
    FM_SEARCH,
    cancel_follow_monitor_search,
    on_follow_monitor_back,
    on_follow_monitor_list,
    on_follow_monitor_noop,
    on_follow_monitor_eventsub_revoked,
    on_follow_monitor_notify_toggle,
    on_follow_monitor_page,
    on_follow_monitor_toggle,
    notify_follow_monitor_live,
    open_follow_monitor_menu,
    restore_follow_live_eventsubs,
    receive_follow_monitor_search,
    start_follow_monitor_search,
)
from handlers.ai_clips import (
    on_ai_clips_callback,
    poll_ai_clips_auto,
    purge_expired_clip_compilations,
    start_ai_clips,
)

from handlers.watch import (
    _WATCH_LANG_RE,
    _WATCH_MAX_CATS,
    _WATCH_MAX_TAGS,
    _WATCH_SUGGEST_N,
    _WATCH_VIEWERS_RE,
    _add_watch_category,
    _bot_lang_to_twitch,
    _fetch_lucky_watch_suggestions,
    _fetch_recommended_promo_streams,
    _fetch_watch_suggestions,
    _fetch_watch_vod_suggestions,
    _format_watch_suggestions,
    _format_watch_vod_suggestions,
    _go_watch_categories_prompt,
    _live_promo_streams,
    _lucky_streams_from_igdb,
    _parse_watch_viewers,
    _premium_channel_badge_html,
    _promo_channel_user_ids,
    _promo_streams_matching,
    _refresh_watch_recommended_flag,
    _resolve_watch_prefs,
    _send_recommended_promo_suggestions,
    _send_watch_suggestions,
    _set_watch_lucky_mode,
    _set_watch_recommended_mode,
    _start_watch_wizard,
    _watch_cats_keyboard,
    _watch_channel_refs,
    _watch_lucky_mode,
    _watch_prefs_from_user_data,
    _watch_prefs_summary,
    _watch_recommended_mode,
    on_watch_again,
    on_watch_create_alerts,
    receive_watch_category_callback,
    receive_watch_category_text,
    receive_watch_delivery_callback,
    receive_watch_delivery_from_suggest,
    receive_watch_dup_callback,
    receive_watch_filters_callback,
    receive_watch_language_callback,
    receive_watch_language_text,
    receive_watch_mode_callback,
    receive_watch_nav_back,
    receive_watch_tags_callback,
    receive_watch_tags_text,
    receive_watch_viewers_callback,
    receive_watch_viewers_text,
    start_watch_lucky,
)
from handlers.release_watch import (
    cancel_release_callback,
    check_release_watch_alerts,
    on_release_delete,
    on_release_find_streams,
    receive_release_dates_callback,
    receive_release_days,
    receive_release_dup_callback,
    receive_release_game_text,
    receive_release_pick,
    start_edit_release_days,
    start_edit_release_platforms,
    start_release_from_game_remind,
    start_release_wizard,
)
from handlers.game_info import (
    cancel_game_info_callback,
    receive_game_info_pick,
    receive_game_info_text,
    start_game_info,
)
from handlers.vod_proxy import (
    cancel_vod_proxy_callback,
    receive_vod_proxy_link,
    start_vod_proxy,
)
from handlers.giveaways import (
    GIVEAWAYS_DISCOUNT,
    cancel_giveaways_discount,
    on_giveaways_callback,
    on_giveaways_discount_clear,
    receive_giveaways_discount,
    start_giveaways_discount,
)
from handlers.giveaway_watch import (
    cancel_giveaway_watch_callback,
    on_giveaway_watch_discount_clear,
    receive_giveaway_watch_discount,
    receive_giveaway_watch_dup,
    receive_giveaway_watch_game_text,
    receive_giveaway_watch_pick,
    receive_giveaway_watch_platforms,
    start_edit_giveaway_watch_discount,
    start_edit_giveaway_watch_platforms,
    start_giveaway_watch_wizard,
)
from handlers.steam_library import (
    cancel_steam_import,
    on_steam_import_mode,
    receive_steam_id_text,
    receive_steam_sync_days,
    start_steam_import_giveaway,
    start_steam_import_release,
)
from handlers.ai_subscription import (
    receive_ai_subscription_callback,
    receive_ai_subscription_text,
    start_ai_subscription,
)
from handlers.wizard import (
    _GATE_FEATURE_LABEL,
    _LIVE_ADDON_CLEAR_KEYS,
    _image_step_keyboard,
    _image_step_prompt,
    _continue_after_delay,
    _delete_old_prompt_text,
    _finish_subscription,
    _go_after_ignore_keywords,
    _go_after_link_preview_step,
    _go_after_repeat,
    _go_alert_type_prompt,
    _go_before_dest_step,
    _go_channel_prompt,
    _go_delay_minutes_prompt,
    _go_delay_prompt,
    _go_dest_prompt,
    _go_ignore_keywords_prompt,
    _go_image_ask_prompt,
    _go_link_preview_prompt,
    _go_repeat_prompt,
    _go_schedule_reminder_ask,
    _go_schedule_reminder_minutes,
    _go_template_prompt,
    _membership_check_blocked,
    _offer_template_typo_fix,
    _parse_dest_input,
    _premium_gate_text,
    _prompt_delete_old,
    _prompt_dest_step,
    _prompt_repeat_step,
    _prompt_schedule_reminder_ask,
    _render_sub_template,
    _send_prompt_with_wizard_inline,
    _set_wizard_back,
    _show_premium_gate,
    _user_can_manage_chat,
    _wizard_back_before_dest,
    _wizard_channel,
    on_premium_gate,
    on_setup_test_alert,
    on_wizard_draft_finish,
    on_wizard_draft_silent,
    on_wizard_draft_topic,
    receive_alert_type,
    receive_advanced_options_next,
    receive_advanced_options_section,
    receive_advanced_options_toggle,
    receive_overlap_options,
    receive_top_donations_template,
    receive_collab_template,
    receive_collab_notify_mode,
    complete_donationalerts_oauth,
    receive_channel,
    receive_channel_dup,
    receive_delay_minutes,
    receive_delay_send,
    receive_delete_fail_notify,
    receive_drops_game_callback,
    receive_delete_old,
    receive_wizard_delete_age_minutes,
    receive_wizard_pin_unpin_minutes,
    receive_dest_chat,
    receive_dest_chat_shared,
    receive_dest_streamer_topic,
    receive_dest_streamer_topic_icon,
    receive_dest_type,
    receive_draft_resume,
    open_dest_request_chat,
    resume_dest_bind_after_start,
    retry_pending_dest_wait,
    try_handle_group_dest_bind_start,
    receive_category_filter_callback,
    receive_category_filter_text,
    receive_ignore_keywords,
    receive_ignore_keywords_back,
    receive_ignore_keywords_global_toggle,
    receive_ignore_keywords_skip,
    receive_image_ask,
    receive_wizard_custom_buttons_callback,
    receive_wizard_custom_buttons_text,
    receive_wizard_multistream_callback,
    receive_wizard_multistream_text,
    receive_image_position,
    receive_image_upload,
    receive_link_preview,
    receive_repeat_allow,
    receive_repeat_mute_minutes,
    receive_repeats_minutes,
    receive_schedule_live_add,
    receive_schedule_reminder_ask,
    receive_schedule_reminder_minutes,
    receive_schedule_cancel_template,
    receive_strip_name_toggle,
    receive_manual_template_toggle,
    receive_end_stream_stats_toggle,
    receive_template,
    receive_template_link,
    receive_template_typo_confirm,
    alert_type_open_other,
    receive_new_sub_other,
    offer_twitch_link_wizard,
    on_twitch_link_decline,
    on_twitch_link_start,
    start_drops_from_digest,
    start_new_subscription,
    wizard_back,
)

from dm_topics import purge_due_dm_topic_user_messages
from handlers.delivery import (
    _TELEGRAM_CAPTION_LIMIT,
    _alert_chat_button_markup,
    _deliver_alert_content,
    _delivery_fail_chat_label,
    _delivery_fail_notice_due,
    _delivery_fail_notified,
    _DELIVERY_FAIL_NOTICE_COOLDOWN,
    _maybe_notify_delivery_failure,
    _message_link,
    _resolve_chat_display_name,
    _send_notification,
    _send_test,
    delete_bot_pin_service_message,
    delete_bot_topic_toggle_service_message,
    on_stored_template_typo_fix,
    purge_expired_blocked_users,
    purge_inactive_users,
    purge_stale_log_tables,
    purge_stale_previous_messages,
    unpin_due_alert_pins,
)

from handlers.subscriptions import (
    LEGACY_IMPORT_TEMPLATES,
    _CART_BETA_ID,
    _EDIT_ALERT_TYPE_ORDER,
    _PAUSE_DAYS_MAX,
    _PENDING_IMPORT_TTL_SEC,
    _PENDING_SYNC_UNFOLLOW_TTL_SEC,
    _SYNC_PERIOD_MAX,
    _SYNC_PERIOD_MIN,
    _alert_type_from_sub,
    _alert_type_pick_keyboard,
    _ask_sync_unfollow_if_needed,
    _cart_items_of_type,
    _cart_present_types,
    _delete_cart_keyboard,
    _delete_cart_view,
    _delete_pick_keyboard,
    _delete_subs_for_owner,
    _deleted_subscriptions_cart_enabled,
    _deliver_import_result,
    _deliver_subs_list,
    _edit_pick_keyboard,
    _edit_present_types,
    _edit_type_keyboard,
    _format_pause_until,
    _format_sub_line,
    _format_subs_overview_lines,
    _format_sync_next,
    _import_result_keyboard,
    _next_sync_iso,
    _owner_sub_number,
    _peek_pending_import,
    _pending_imports,
    _pending_sync_unfollows,
    _pop_pending_import,
    _run_followed_import,
    _show_delete_cart,
    _store_delete_cart_state,
    _store_pending_import,
    _sub_in_current_mode,
    _subs_for_owner,
    _subs_kb,
    _subs_toggle_keyboard,
    _sync_owner_follows,
    _sync_result_notes,
    cancel_pause_notifications,
    complete_twitch_import,
    delete_menu,
    edit_menu,
    handle_pause_sub_start_arg,
    import_followed_as_subscriptions,
    list_subscriptions,
    migrate_import_sync_subscriptions,
    on_delete_cart_clear,
    on_delete_cart_open,
    on_delete_cart_page,
    on_delete_cart_page_noop,
    on_delete_cart_restore_go,
    on_delete_cart_sel,
    on_delete_cart_type,
    on_delete_clear,
    on_delete_all,
    on_delete_all_confirm,
    on_delete_go,
    on_delete_sel,
    on_delete_type,
    on_delivery_fail_delete,
    on_edit_bool_menu,
    on_edit_change_type_click,
    on_edit_copy_click,
    on_edit_copy_change_click,
    on_edit_test_alert_click,
    on_edit_game_delivery,
    on_edit_game_mature,
    on_edit_pick,
    on_edit_section,
    on_edit_set,
    on_edit_type,
    on_edit_type_pick,
    on_edit_type_pick_cancel,
    on_enable_all,
    on_import_enable,
    on_import_mode_once,
    on_import_mode_sync,
    on_import_oauth_manual,
    on_list_type,
    on_list_steam_sync_toggle,
    on_list_page,
    on_list_page_noop,
    on_list_delete,
    on_list_delete_confirm,
    on_edit_page,
    on_edit_page_noop,
    on_delete_page,
    on_delete_page_noop,
    on_share_accept,
    on_share_decline,
    on_share_dup_continue,
    on_share_dup_edit,
    on_share_show,
    on_alert_dup_continue,
    on_alert_dup_edit,
    offer_shared_alert,
    on_sync_change_period,
    on_sync_disable,
    receive_edit_game_language_callback,
    receive_edit_game_language_text,
    receive_edit_game_tags_callback,
    receive_edit_game_tags_text,
    receive_edit_game_viewers_callback,
    receive_edit_game_viewers_text,
    start_edit_game_field,
    on_sync_now,
    on_sync_unfollow_answer,
    on_toggle,
    on_alert_pause,
    on_welcome_demo_delete,
    on_welcome_demo_enable,
    on_welcome_demo_offer_new,
    on_welcome_demo_offer_no,
    on_welcome_demo_offer_yes,
    offer_due_welcome_demos,
    offer_due_wizard_draft_reminds,
    on_wizard_draft_remind_go,
    on_menu_subs_cart,
    on_menu_subs_delete,
    open_cart_menu,
    open_subscriptions_menu,
    open_sync_settings,
    receive_pause_notifications_days,
    receive_sync_days,
    start_edit_dest,
    start_edit_category_filter,
    start_edit_ignore_keywords,
    start_edit_custom_buttons,
    start_edit_multistream,
    start_edit_repeat_mute,
    start_edit_repeats,
    receive_edit_repeats,
    start_edit_overlap,
    receive_edit_overlap,
    start_edit_template,
    start_manual_template_setup,
    start_edit_top_donations,
    start_pause_from_menu_subs,
    start_pause_notifications,
    start_twitch_import,
    cancel_twitch_import,
    sync_twitch_follows,
    receive_edit_category_filter_callback,
    receive_edit_category_filter_text,
    receive_edit_nav_back,
    receive_edit_ignore_keywords,
    receive_edit_ignore_keywords_skip,
    receive_edit_custom_buttons_callback,
    receive_edit_custom_buttons_text,
    receive_edit_multistream_callback,
    receive_edit_multistream_text,
)

logger = logging.getLogger(__name__)

(
    LANG_SELECT,
    ALERT_TYPE,
    CHANNEL,
    CHANNEL_DUP,
    DRAFT_RESUME,
    TEMPLATE,
    TEMPLATE_TYPO_CONFIRM,
    IMAGE_ASK,
    IMAGE_UPLOAD,
    IMAGE_POSITION,
    IGNORE_KEYWORDS,
    CATEGORY_FILTER,
    ADVANCED_OPTIONS,
    LINK_PREVIEW,
    DELAY_SEND,
    DELAY_MINUTES,
    REPEAT_ALLOW,
    REPEAT_MUTE_MINUTES,
    REPEATS_MINUTES,
    OVERLAP_OPTIONS,
    SCHEDULE_REMINDER_ASK,
    SCHEDULE_REMINDER_MINUTES,
    SCHEDULE_CANCEL_TEMPLATE,
    CUSTOM_BUTTONS,
    MULTISTREAM,
    TOP_DONATIONS_TEMPLATE,
    COLLAB_TEMPLATE,
    COLLAB_NOTIFY_MODE,
    CHAT_BUTTON_ASK,
    DEST_TYPE,
    DEST_STREAMER_TOPIC,
    DEST_STREAMER_TOPIC_ICON,
    DEST_CHAT,
    DELETE_OLD,
    DELETE_FAIL_NOTIFY,
    SCHEDULE_LIVE_ASK,
    EDIT_TEMPLATE,
    EDIT_IGNORE_KEYWORDS,
    EDIT_CATEGORY_FILTER,
    EDIT_DELAY,
    EDIT_REPEAT,
    EDIT_REPEATS,
    EDIT_OVERLAP,
    EDIT_SCHEDULE_REMINDER,
    EDIT_SCHEDULE_CANCEL,
    EDIT_DELETE_AGE,
    EDIT_PIN_UNPIN,
    EDIT_COLLAB,
    EDIT_COLLAB_NOTIFY,
    EDIT_CUSTOM_BUTTONS,
    EDIT_MULTISTREAM,
    ADMIN_MSG_TYPE,
    ADMIN_MSG_TEXT,
    ADMIN_MSG_SCHEDULE,
    ADMIN_SB_EDIT_TEXT,
    ADMIN_SB_EDIT_SCHEDULE,
    STREAM_SCHEDULE_CONFIRM,
    STREAM_SCHEDULE_GAME,
    STREAM_SCHEDULE_TIME,
    STREAM_SCHEDULE_PUBLISH,
    STREAM_SCHEDULE_DURATION,
    STREAM_SCHEDULE_TZ,
    SYNC_DAYS,
    PREMIUM_GATE,
    WATCH_PICK,
    WATCH_CATEGORIES,
    WATCH_DUP,
    WATCH_FILTERS,
    WATCH_TAGS,
    WATCH_VIEWERS,
    WATCH_LANGUAGE,
    WATCH_DELIVERY,
    GLOBAL_IGNORE_KEYWORDS,
    GLOBAL_IGNORE_IGDB,
    GLOBAL_IGNORE_IGDB_DELETE,
    ADMIN_MSG_AUDIENCE,
    ADMIN_MSG_IDS,
    STREAM_SCHEDULE_MODE,
    STREAM_SCHEDULE_FIX_DAY,
    STREAM_SCHEDULE_FIX_GAME,
    STREAM_SCHEDULE_FIX_TIME,
    STREAM_SCHEDULE_FIX_SLOTS,
    STREAM_SCHEDULE_MORE,
    PAUSE_ALERTS_DAYS,
    STREAM_SCHEDULE_VACATION,
    STREAM_SCHEDULE_VACATION_AUTO,
    RELEASE_SEARCH,
    RELEASE_PICK,
    RELEASE_DUP,
    RELEASE_DATES,
    RELEASE_DAYS,
    GIVEAWAY_WATCH_SEARCH,
    GIVEAWAY_WATCH_PICK,
    GIVEAWAY_WATCH_DUP,
    GIVEAWAY_WATCH_PLATFORMS,
    GIVEAWAY_WATCH_DISCOUNT,
    GAME_INFO_SEARCH,
    GAME_INFO_PICK,
    VOD_PROXY_LINK,
    TEMPLATE_LINK,
    _CONV_STATE_RESERVED_A,
    _CONV_STATE_RESERVED_B,
    _CONV_STATE_RESERVED_C,
    AI_SUB_PROMPT,
    AI_SUB_CONFIRM,
    STEAM_LIB_ID,
    STEAM_LIB_MODE,
    STEAM_LIB_SYNC_DAYS,
    MANUAL_TEMPLATE_CONFIRM,
    DELETE_AGE_MINUTES,
    PIN_UNPIN_MINUTES,
) = range(111)

def _delay_current_label(minutes: int, lang: str) -> str:
    if minutes <= 0:
        return t("edit_delay_current_none", lang)
    return t("edit_delay_current", lang, minutes=minutes)


def _repeat_current_label(minutes: int, lang: str) -> str:
    if minutes <= 0:
        return t("edit_repeat_current_allow", lang)
    return t("edit_repeat_current_mute", lang, minutes=minutes)


def _schedule_reminder_current_label(minutes: int, lang: str) -> str:
    if minutes <= 0:
        return t("edit_schedule_reminder_current_off", lang)
    return t("edit_schedule_reminder_current", lang, minutes=minutes)


def _ignore_keywords_current_label(keywords: str, lang: str) -> str:
    if not keywords.strip():
        return t("ignore_keywords_current_none", lang)
    return keywords


def _effective_ignore_keywords(sub: Subscription, db: Database) -> str:
    if not sub.use_global_ignore:
        return sub.ignore_keywords
    return merge_ignore_keywords(
        sub.ignore_keywords, db.get_global_ignore_keywords(sub.owner_id)
    )


def _ignore_keywords_note(keywords: str, use_global: bool, lang: str) -> str:
    if keywords.strip() and use_global:
        return t("ignore_keywords_yes_global_note", lang, keywords=keywords)
    if keywords.strip():
        return t("ignore_keywords_yes_note", lang, keywords=keywords)
    if use_global:
        return t("ignore_keywords_global_only_note", lang)
    return t("ignore_keywords_no_note", lang)


def _help_text(lang: str) -> str:
    return t(
        "help",
        lang,
        btn_new=btn("new", lang),
        btn_import_twitch=btn("import_twitch", lang),
        btn_list=btn("list", lang),
        btn_alert_history=btn("alert_history", lang),
        btn_other=btn("other", lang),
        btn_follow_monitor=btn("follow_monitor", lang),
        btn_ai_clips=btn("ai_clips", lang),
        btn_whisper_alerts=btn("whisper_alerts", lang),
        btn_create_schedule=btn("create_schedule", lang),
        btn_watch=btn("watch", lang),
        btn_chat=btn("chat", lang),
        btn_game_info=btn("game_info", lang),
        btn_channel_stats=btn("channel_stats", lang),
        btn_audio_watch=btn("audio_watch", lang),
        btn_vod_proxy=btn("vod_proxy", lang),
        btn_settings=btn("settings", lang),
        btn_feedback=btn("feedback", lang),
        alert_type_game=t("alert_type_game", lang),
    )


async def _prompt_language(update: Update) -> int:
    await update.effective_message.reply_text(
        t("lang_pick", DEFAULT_LOCALE),
        reply_markup=language_keyboard(),
    )
    return LANG_SELECT


# Deferred opt-in demo: offer only if the user still has zero subscriptions.
WELCOME_DEMO_OFFER_AFTER_SEC = 24 * 3600
WELCOME_DEMO_DELAY_MINUTES = 10


def _welcome_demo_candidates(db: Database, lang: str) -> list[str]:
    candidates = list(prem.list_promo_channel_logins(db) or [])
    if not candidates:
        candidates = [prem.twitch_channel_login() or "marfapr"]
    promo = (prem.twitch_channel_login() or "marfapr").lower()
    if (lang or "").lower() in ("en", "it", "es"):
        candidates = [c for c in candidates if str(c).lower() != promo]
    return candidates


async def _ensure_welcome_premium_channel_subscription(
    application: Application,
    bot,
    user_id: int,
    lang: str,
    *,
    enabled: bool = False,
) -> tuple[int, str, bool] | None:
    """Opt-in demo: random offline Premium channel (config + paid).

    Creates (or reuses) a live-start DM alert with a short post-live delay.
    English/Italian locales skip the config promo channel (default marfapr);
    other paid premium_channels are still eligible. Live channels are skipped.
    """
    db: Database = application.bot_data["db"]
    twitch: TwitchClient = application.bot_data["twitch"]
    candidates = _welcome_demo_candidates(db, lang)
    if not candidates:
        return None
    random.shuffle(candidates)
    for login in candidates:
        login_l = str(login).lower()
        for sub in _subs_for_owner(db, user_id):
            if (
                sub.twitch_username == login_l
                and sub.notify_on_live
                and not sub.notify_on_category_change
                and not sub.notify_on_end
            ):
                if enabled and not sub.enabled:
                    db.toggle_subscription(sub.id, user_id)
                    return sub.id, login_l, True
                return sub.id, login_l, bool(sub.enabled)
        user = await asyncio.to_thread(twitch.get_user, login)
        if not user:
            logger.warning("Welcome premium seed: Twitch user %s not found", login)
            continue
        uid = str(user["id"])
        uname = str(user.get("login") or login).lower()
        live = await asyncio.to_thread(twitch.get_live_streams, [uid])
        if uid in live:
            continue
        sub_id = db.add_subscription(
            owner_id=user_id,
            twitch_username=uname,
            twitch_user_id=uid,
            message_template=t("import_default_template", lang),
            dest_type="dm",
            chat_id=user_id,
            thread_id=None,
            disable_link_preview=True,
            enabled=bool(enabled),
            delay_minutes=WELCOME_DEMO_DELAY_MINUTES,
            # Welcome seed is not is_demo, but still a first-run demo alert.
            suppress_repeat_minutes=prem.DEMO_SUPPRESS_REPEAT_MINUTES,
            notify_on_live=True,
            notify_on_end=False,
            notify_on_category_change=False,
            is_demo=False,
        )
        analytics.capture(
            user_id,
            "welcome_demo_subscription_created",
            {
                "sub_id": sub_id,
                "enabled": bool(enabled),
                "channel": uname,
                "delay_minutes": WELCOME_DEMO_DELAY_MINUTES,
            },
        )
        return sub_id, uname, bool(enabled)
    return None


async def _pick_welcome_demo_channel(
    application: Application, user_id: int, lang: str
) -> str | None:
    """Offline promo login for the deferred offer text (no DB write)."""
    db: Database = application.bot_data["db"]
    twitch: TwitchClient = application.bot_data["twitch"]
    candidates = _welcome_demo_candidates(db, lang)
    if not candidates:
        return None
    random.shuffle(candidates)
    for login in candidates:
        user = await asyncio.to_thread(twitch.get_user, login)
        if not user:
            continue
        uid = str(user["id"])
        uname = str(user.get("login") or login).lower()
        live = await asyncio.to_thread(twitch.get_live_streams, [uid])
        if uid in live:
            continue
        return uname
    return None


async def _send_welcome_bundle(
    application: Application,
    bot,
    chat_id: int,
    user_id: int,
    lang: str,
    *,
    first_start: bool = False,
    lucky_nth: int | None = None,
) -> None:
    from message_fx import message_fx_disabled
    from i18n import welcome_start_keyboard

    db: Database = application.bot_data["db"]
    await sync_stream_chat_menu_button(bot, db, user_id)
    from outbound_messages import note_outbound

    # Inline CTAs on welcome; sticky main menu via pulse (one message = one markup).
    with message_fx_disabled():
        await bot.send_message(
            chat_id,
            t("start_welcome", lang),
            reply_markup=welcome_start_keyboard(lang),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    await _pulse_reply_keyboard(
        bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )
    note_outbound(user_id, "welcome")
    if lucky_nth:
        await grant_and_announce_lucky_nth(
            bot, db, user_id=user_id, lang=lang, user_count=int(lucky_nth)
        )
    if not first_start:
        return
    # Own streamer first: schedule opt-in demo only if still zero subs after 24h.
    due = int(datetime.now(timezone.utc).timestamp()) + WELCOME_DEMO_OFFER_AFTER_SEC
    db.set_welcome_demo_due_at(user_id, due)
    analytics.capture(
        user_id,
        "welcome_demo_offer_scheduled",
        {"due_at": due, "after_sec": WELCOME_DEMO_OFFER_AFTER_SEC},
    )


async def on_welcome_start_new(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Inline «Новая подписка» on ``start_welcome`` → subscription wizard."""
    query = update.callback_query
    await query.answer()
    analytics.capture(query.from_user.id, "welcome_start_new")
    return await start_new_subscription(update, context)


async def on_welcome_start_help(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Inline «Помощь» on ``start_welcome`` → Help / feedback screen."""
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    await _send_feedback_help(
        context.bot,
        reply_chat_id(update),
        user_id=user_id,
        lang=lang,
    )
    return ConversationHandler.END


async def _send_welcome(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    first_start: bool = False,
    lucky_nth: int | None = None,
) -> int:
    user_id = update.effective_user.id
    # Share/gift deep-link first start: skip welcome demo.
    seed_demo = first_start and not context.user_data.get(
        "pending_share_token"
    ) and not context.user_data.get("pending_gift_token")
    await _send_welcome_bundle(
        context.application,
        context.bot,
        update.effective_chat.id,
        user_id,
        lang,
        first_start=seed_demo,
        lucky_nth=lucky_nth,
    )
    await _maybe_offer_pending_share(context, user_id, lang)
    from handlers.premium_gift import maybe_offer_pending_gift

    await maybe_offer_pending_gift(context, user_id, lang)
    return ConversationHandler.END


async def _maybe_offer_pending_share(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, lang: str
) -> None:
    token = context.user_data.pop("pending_share_token", None)
    if not token:
        return
    db: Database = context.application.bot_data["db"]
    await offer_shared_alert(context.bot, db, user_id, lang, str(token))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    # `is True`: MagicMock.is_bot must not look like a bot in self_check.
    if user is None or getattr(user, "is_bot", False) is True:
        return ConversationHandler.END
    if await handle_alert_history_start_arg(update, context):
        return ConversationHandler.END
    if await handle_pause_sub_start_arg(update, context):
        return ConversationHandler.END
    # startgroup=bind can surface as private /start bind when the bot is already
    # in the chat — do not wipe the wizard; offer Request Chat picker instead.
    if context.args and str(context.args[0]).lower() == "bind":
        resumed = await resume_dest_bind_after_start(update, context)
        if resumed is not None:
            return resumed
    context.user_data.clear()
    db: Database = context.application.bot_data["db"]
    user_id = user.id
    is_first_start = not db.user_exists(user_id)
    db.upsert_user(user_id)
    topics_variant: str | None = None
    lucky_nth: int | None = None
    if is_first_start:
        # PostHog flag evaluation is a blocking HTTPS request; keep it off the
        # single event loop so other users, alerts and the health probe run.
        topics_variant = await asyncio.to_thread(
            analytics.apply_topics_default_experiment, db, user_id
        )
        from config import ENABLE_PREMIUM
        import premium_lucky as lucky

        n = db.count_users()
        if ENABLE_PREMIUM and lucky.is_nth_milestone(n):
            lucky_nth = n
    _apply_referral_start_arg(db, user_id, context.args)
    _apply_share_start_arg(db, context, context.args)
    from handlers.premium_gift import apply_gift_start_arg

    apply_gift_start_arg(db, context, context.args)
    start_arg = _start_arg_kind(context.args)
    if start_arg:
        db.set_user_start_arg(user_id, start_arg)
    lang = db.get_user_locale(user_id)
    started_props = {
        "has_locale": bool(lang),
        "has_start_arg": bool(context.args),
        "start_arg": start_arg,
        "is_first_start": is_first_start,
    }
    if start_arg == "website":
        started_props["from_website"] = True
    if topics_variant is not None:
        started_props["topics_default_variant"] = topics_variant
    analytics.capture(user_id, "bot_started", started_props)
    if not lang:
        context.user_data["after_lang"] = "welcome"
        context.user_data["first_welcome"] = is_first_start
        if lucky_nth is not None:
            context.user_data["lucky_nth"] = lucky_nth
        return await _prompt_language(update)
    return await _send_welcome(
        update, context, lang, first_start=is_first_start, lucky_nth=lucky_nth
    )


def _start_arg_kind(args: list[str] | None) -> str:
    if not args:
        return ""
    raw = (args[0] or "").strip()
    # Landing CTAs use https://t.me/<bot>?start=site
    if raw == "site":
        return "website"
    if raw.startswith("ref_"):
        return "referral"
    if raw.startswith("share_"):
        return "share"
    if raw.startswith("gift_"):
        return "gift"
    if raw.startswith("ah_"):
        return "alert_history"
    if raw.startswith("pause_"):
        return "pause"
    return "other" if raw else ""


def _apply_referral_start_arg(db: Database, user_id: int, args: list[str] | None) -> None:
    from config import ENABLE_PARTNER

    if not ENABLE_PARTNER:
        return
    if not args:
        return
    raw = (args[0] or "").strip()
    if not raw.startswith("ref_"):
        return
    try:
        referrer_id = int(raw[4:])
    except ValueError:
        return
    db.set_referred_by(user_id, referrer_id)


def _apply_share_start_arg(
    db: Database, context: ContextTypes.DEFAULT_TYPE, args: list[str] | None
) -> None:
    if not args:
        return
    raw = (args[0] or "").strip()
    if not raw.startswith("share_"):
        return
    token = raw[6:].strip()
    if not token or db.get_alert_share_snapshot(token) is None:
        return
    context.user_data["pending_share_token"] = token


async def receive_language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = query.data.split(":", 1)[1]
    if lang not in SUPPORTED_LOCALES:
        lang = DEFAULT_LOCALE
    db: Database = context.application.bot_data["db"]
    db.set_user_locale(query.from_user.id, lang)
    if db.get_schedule_utc_offset_minutes(query.from_user.id) is None:
        db.set_schedule_utc_offset_minutes(
            query.from_user.id, default_utc_offset_minutes_for_locale(lang)
        )
    analytics.capture(
        query.from_user.id,
        "locale_set",
        {"locale": lang, "$set": {"locale": lang}},
    )
    after = context.user_data.pop("after_lang", "welcome")
    first_start = context.user_data.pop("first_welcome", False)
    lucky_nth = context.user_data.pop("lucky_nth", None)
    await sync_stream_chat_menu_button(context.bot, db, query.from_user.id)
    chat_id = reply_chat_id(update)
    # Drop the language-pick bubble so the next send is the only screen
    # (welcome/help/settings + reply keyboard). editMessageText cannot attach
    # a ReplyKeyboardMarkup.
    try:
        await query.delete_message()
    except BadRequest:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
    if after == "help":
        await _send_feedback_help(
            context.bot,
            chat_id,
            user_id=query.from_user.id,
            lang=lang,
        )
        return ConversationHandler.END
    if after == "settings":
        from bot_helpers import _settings_inline

        await context.bot.send_message(
            chat_id,
            t("menu_settings", lang),
            reply_markup=_settings_inline(lang, db, query.from_user.id),
        )
        return ConversationHandler.END
    if after == "bot_settings":
        from handlers.settings import _send_bot_settings_screen

        await _send_bot_settings_screen(
            context.bot, chat_id, db, query.from_user.id, lang
        )
        return ConversationHandler.END
    await _send_welcome_bundle(
        context.application,
        context.bot,
        chat_id,
        query.from_user.id,
        lang,
        first_start=first_start
        and not context.user_data.get("pending_share_token")
        and not context.user_data.get("pending_gift_token"),
        lucky_nth=int(lucky_nth) if lucky_nth else None,
    )
    await _maybe_offer_pending_share(context, query.from_user.id, lang)
    from handlers.premium_gift import maybe_offer_pending_gift

    await maybe_offer_pending_gift(context, query.from_user.id, lang)
    return ConversationHandler.END


async def _save_edit_image(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    file_id = context.user_data.get("image_file_id") or None
    position = str(context.user_data.get("image_position") or "") if file_id else ""
    fields: dict = {
        "image_file_id": file_id,
        "image_position": position,
    }
    if file_id:
        fields["disable_link_preview"] = True
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        update_defaults_draft(context.user_data, **fields)
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not db.update_subscription(sub_id, owner_id, **fields):
        await context.bot.send_message(owner_id, t("sub_not_found", lang))
    else:
        await context.bot.send_message(
            owner_id,
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def start_edit_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    if context.user_data.get("editing_defaults") or (
        query.data or ""
    ).startswith("defedit:"):
        from stream_alert_defaults import (
            draft_as_subscription,
            ensure_defaults_draft,
        )

        context.user_data["editing_defaults"] = True
        draft = ensure_defaults_draft(context.user_data, db, query.from_user.id)
        sub = draft_as_subscription(draft, owner_id=query.from_user.id)
        sub_id = 0
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if bool(getattr(sub, "use_stream_defaults", False)):
            await query.answer(t("stream_defaults_locked", lang), show_alert=True)
            return ConversationHandler.END
        if bool(getattr(sub, "manual_template", False)):
            await query.answer(
                t("manual_template_cover_locked", lang), show_alert=True
            )
            return ConversationHandler.END
    await query.answer()
    has_image = bool(sub.image_file_id)
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["stream_platform"] = str(
        getattr(sub, "stream_platform", "") or "twitch"
    )
    import stream_platforms as sp

    context.user_data["external_stream"] = sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=sub.twitch_user_id,
    )
    context.user_data["edit_has_image"] = has_image
    context.user_data["message_template"] = sub.message_template or ""
    if has_image:
        context.user_data["image_file_id"] = sub.image_file_id
        context.user_data["image_position"] = sub.image_position or ""
        if not is_dynamic_alert_image(sub.image_file_id):
            context.user_data["image_backup_file_id"] = sub.image_file_id
            context.user_data["image_backup_position"] = sub.image_position or ""
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        query.from_user.id,
        _image_step_prompt(context, lang, has_image=has_image),
        reply_markup=_image_step_keyboard(
            context,
            lang,
            has_image=has_image,
            fid=sub.image_file_id,
        ),
    )
    return IMAGE_ASK


async def delete_edit_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    owner_id = query.from_user.id
    if not db.update_subscription(
        sub_id,
        owner_id,
        image_file_id=None,
        image_position="",
    ):
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        owner_id,
        t("edit_updated", lang, sub_id=sub_num),
        reply_markup=edit_updated_keyboard(int(sub_id), lang),
    )
    context.user_data.clear()
    return ConversationHandler.END


async def _save_edit_template(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    template: str,
) -> int:
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    template = strip_code_around_links(template)
    if bool(context.user_data.get("end_stream_stats")) and (
        context.user_data.get("alert_type") == "end"
        or context.user_data.get("notify_on_end")
    ):
        from end_stream_stats import with_end_stream_stats

        template = with_end_stream_stats(
            template,
            lang,
            str(context.user_data.get("stream_platform") or "twitch"),
        )
    elif context.user_data.get("alert_type") == "end" or context.user_data.get(
        "notify_on_end"
    ):
        from end_stream_stats import strip_end_stream_stats

        template = strip_end_stream_stats(
            template, str(context.user_data.get("stream_platform") or "twitch")
        )
    preview_disabled = context.user_data.pop("pending_template_preview_disabled", None)
    if preview_disabled is None and update.effective_message:
        preview_disabled = _is_link_preview_disabled(update.effective_message)
    if preview_disabled is None:
        preview_disabled = False
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        fields: dict[str, object] = {
            "message_template": template,
            "disable_link_preview": bool(preview_disabled),
        }
        if "strip_name_mentions" in context.user_data:
            fields["strip_name_mentions"] = bool(
                context.user_data.get("strip_name_mentions")
            )
        update_defaults_draft(context.user_data, **fields)
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    sub = db.get_subscription(sub_id, owner_id)
    fields = {
        "message_template": template,
        "disable_link_preview": bool(preview_disabled),
    }
    if "strip_name_mentions" in context.user_data:
        fields["strip_name_mentions"] = bool(context.user_data.get("strip_name_mentions"))
    if not db.update_subscription(sub_id, owner_id, **fields):
        await context.bot.send_message(owner_id, t("sub_not_found", lang))
    else:
        await context.bot.send_message(
            owner_id,
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    # Conversation ends before group=2 offer_twitch_link_wizard; skip that same update.
    if update.update_id is not None:
        context.chat_data["_skip_twitch_link_offer_update_id"] = update.update_id
    context.user_data.clear()
    return ConversationHandler.END


async def _prompt_edit_template(
    *,
    bot,
    user_id: int,
    lang: str,
    sub: Subscription,
    sub_num: int,
    reply_markup=None,
    edit_query=None,
) -> None:
    from twitch import template_uses_html

    manual = bool(getattr(sub, "manual_template", False))
    placeholders_link = placeholders_link_html(lang)
    stats_hint = ""
    if bool(getattr(sub, "notify_on_end", False)):
        stats_hint = "\n\n" + t("end_stream_stats_hint", lang)
    # Manual template is written per alert: the stored format is not what goes out.
    if manual:
        text = t(
            "edit_template_prompt_manual",
            lang,
            sub_id=sub_num,
            placeholders_link=placeholders_link,
        ) + stats_hint
    else:
        from twitch import normalize_template_html

        tmpl = normalize_template_html(sub.message_template or "")
        if bool(getattr(sub, "notify_on_end", False)) and bool(
            getattr(sub, "end_stream_stats", False)
        ):
            from end_stream_stats import with_end_stream_stats

            tmpl = with_end_stream_stats(
                tmpl, lang, getattr(sub, "stream_platform", None)
            )
        uses_html = template_uses_html(tmpl)
        preview = render_template(
            tmpl,
            sub.twitch_username,
            "Just Chatting",
            t("preview_stream", lang),
            escape_html=uses_html,
        )
        # Both blocks are outside <code> so <tg-emoji> can render (Telegram
        # ignores custom emoji inside code; escaped tags look "broken").
        if uses_html:
            current_s, preview_s = tmpl, preview
        else:
            current_s, preview_s = html.escape(tmpl), html.escape(preview)
        text = t(
            "edit_template_prompt",
            lang,
            sub_id=sub_num,
            placeholders_link=placeholders_link,
            current=current_s,
            preview=preview_s,
        ) + stats_hint
    show_stats = bool(getattr(sub, "notify_on_end", False))
    kb = (
        reply_markup
        if reply_markup is not None
        else template_strip_keyboard(
            lang,
            show_strip=False,
            show_back=True,
            show_cancel=True,
            manual=manual,
            show_stats=show_stats,
            stats=bool(getattr(sub, "end_stream_stats", False)),
        )
    )
    if edit_query is not None:
        try:
            await edit_query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except BadRequest:
            pass
        return
    await _send_prompt_with_wizard_inline(
        bot,
        user_id,
        text,
        lang,
        inline_markup=kb,
        back=False,
        disable_web_page_preview=True,
    )


async def start_edit_delay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    if context.user_data.get("editing_defaults") or (
        query.data or ""
    ).startswith("defedit:"):
        from stream_alert_defaults import (
            draft_as_subscription,
            ensure_defaults_draft,
        )

        context.user_data["editing_defaults"] = True
        draft = ensure_defaults_draft(context.user_data, db, query.from_user.id)
        sub = draft_as_subscription(draft, owner_id=query.from_user.id)
        sub_id = 0
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if bool(getattr(sub, "use_stream_defaults", False)):
            await query.answer(t("stream_defaults_locked", lang), show_alert=True)
            return ConversationHandler.END
    if not await prem.has_feature(
        context.bot,
        db,
        query.from_user.id,
        "delay",
        channel=sub.twitch_username if sub.twitch_username != "—" else None,
    ):
        from premium_handlers import send_premium_screen

        await query.answer()
        await query.edit_message_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await send_premium_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="edit_delay",
            feature="delay",
        )
        return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    current = _delay_current_label(sub.delay_minutes, lang)
    sub_num = (
        0
        if context.user_data.get("editing_defaults")
        else _owner_sub_number(db, query.from_user.id, sub_id)
    )
    await query.answer()
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        query.from_user.id,
        t("edit_delay_prompt", lang, sub_id=sub_num, current=current),
        reply_markup=_edit_step_nav(lang),
    )
    return EDIT_DELAY


async def receive_edit_delay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return EDIT_DELAY
    if not raw.isdigit():
        await update.effective_message.reply_text(
            t("minutes_zero_or_positive_invalid", lang)
        )
        return EDIT_DELAY

    delay_minutes = int(raw)
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        update_defaults_draft(context.user_data, delay_minutes=delay_minutes)
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not db.update_subscription(sub_id, owner_id, delay_minutes=delay_minutes):
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def start_edit_schedule_reminder(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
        if int(sub.schedule_reminder_minutes or 0) > 0:
            from stream_alert_defaults import update_defaults_draft
            from handlers.stream_defaults import show_defaults_editor

            update_defaults_draft(
                context.user_data,
                schedule_reminder_minutes=0,
                schedule_reminder_configured=True,
            )
            await show_defaults_editor(update, context, edit_message=True)
            return ConversationHandler.END
        context.user_data["edit_sub_id"] = 0
        context.user_data["wizard_edit"] = True
        current_label = _schedule_reminder_current_label(
            sub.schedule_reminder_minutes, lang
        )
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t(
                "edit_schedule_reminder_prompt",
                lang,
                sub_id=0,
                current=current_label,
            ),
            reply_markup=_edit_step_nav(lang),
        )
        return EDIT_SCHEDULE_REMINDER

    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or not sub.schedule_reminder_configured:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END

    async def _reshow(current: Subscription) -> None:
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=current.twitch_username
        )
        section = _current_edit_section(context, "sched_remind")
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=current.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                current, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    has_schedule = True
    try:
        has_schedule = await asyncio.to_thread(
            twitch.has_channel_schedule, sub.twitch_user_id
        )
    except Exception:
        logger.exception(
            "Twitch schedule check failed for edit sub %s", sub.twitch_user_id
        )
        # ponytail: on API failure keep current setting; only disable on confirmed 404/absent
        has_schedule = True

    if not has_schedule:
        db.update_subscription(
            sub_id, query.from_user.id, schedule_reminder_minutes=0
        )
        current = db.get_subscription(sub_id, query.from_user.id) or sub
        await query.edit_message_text(t("edit_schedule_reminder_no_schedule", lang))
        await context.bot.send_message(
            reply_chat_id(update),
            t(
                "edit_updated",
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
            ),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
        return ConversationHandler.END

    # Checkbox on → ask minutes; already on → turn off.
    if int(sub.schedule_reminder_minutes or 0) > 0:
        db.update_subscription(sub_id, query.from_user.id, schedule_reminder_minutes=0)
        current = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow(current)
        return ConversationHandler.END

    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    current_label = _schedule_reminder_current_label(sub.schedule_reminder_minutes, lang)
    sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t(
            "edit_schedule_reminder_prompt",
            lang,
            sub_id=sub_num,
            current=current_label,
        ),
        reply_markup=_edit_step_nav(lang),
    )
    return EDIT_SCHEDULE_REMINDER


async def receive_edit_schedule_reminder(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return EDIT_SCHEDULE_REMINDER
    if not raw.isdigit():
        await update.effective_message.reply_text(
            t("minutes_zero_or_positive_invalid", lang)
        )
        return EDIT_SCHEDULE_REMINDER

    minutes = int(raw)
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        update_defaults_draft(
            context.user_data,
            schedule_reminder_minutes=minutes,
            schedule_reminder_configured=True,
        )
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not db.update_subscription(
        sub_id, owner_id, schedule_reminder_minutes=minutes
    ):
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        if minutes > 0:
            from handlers.background_jobs import sync_optional_jobs

            sync_optional_jobs(context.application.job_queue, db)
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


def _delete_age_current_label(minutes, lang: str) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = 2820
    if minutes <= 0:
        return t("edit_delete_age_current_never", lang)
    if minutes >= 2820:
        return t("edit_delete_age_current_default", lang)
    return t("edit_val_minutes", lang, minutes=minutes)


def _pin_unpin_current_label(minutes, lang: str) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = -1
    if minutes < 0:
        return t("edit_pin_unpin_current_end", lang)
    if minutes == 0:
        return t("edit_pin_unpin_current_never", lang)
    return t("edit_val_minutes", lang, minutes=minutes)


async def _reshow_edit_menu_after_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE, sub, field: str
) -> None:
    """Reshow the subscription edit menu after an instant toggle (edit_f path)."""
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    show_adv = await prem.advanced_mode_on(
        context.bot, db, query.from_user.id, channel=sub.twitch_username
    )
    section = _current_edit_section(context, field)
    await query.edit_message_text(
        _edit_menu_text(
            lang,
            sub_id=_owner_sub_number(db, query.from_user.id, sub.id),
            username=sub.twitch_username,
            show_advanced=show_adv,
            section=section,
        ),
        reply_markup=_edit_options_for_sub(
            sub, lang, show_advanced=show_adv, db=db, section=section
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def _start_edit_minutes_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE, field: str
) -> int:
    """Shared entry for delete_old / pin_message.

    Turning the option OFF applies immediately (minutes are kept for re-enable);
    turning it ON asks for the minutes value first.
    """
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    is_delete = field == "delete_old"
    state = EDIT_DELETE_AGE if is_delete else EDIT_PIN_UNPIN
    feature = "delete_prev" if is_delete else "pin_message"
    toggle_key = "delete_previous" if is_delete else "pin_message"
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]

    if context.user_data.get("editing_defaults") or (
        query.data or ""
    ).startswith("defedit:"):
        from stream_alert_defaults import (
            draft_as_subscription,
            ensure_defaults_draft,
        )

        context.user_data["editing_defaults"] = True
        draft = ensure_defaults_draft(context.user_data, db, query.from_user.id)
        sub = draft_as_subscription(draft, owner_id=query.from_user.id)
        sub_id = 0
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if bool(getattr(sub, "use_stream_defaults", False)):
            await query.answer(t("stream_defaults_locked", lang), show_alert=True)
            return ConversationHandler.END
        if sub.dest_type == "dm":
            await query.answer()
            await _reshow_edit_menu_after_toggle(update, context, sub, field)
            return ConversationHandler.END
        if not await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            feature,
            channel=sub.twitch_username,
        ):
            from premium_handlers import send_premium_screen

            await query.answer()
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source=f"edit_{field}",
                feature=feature,
            )
            return ConversationHandler.END

    await query.answer()
    if bool(getattr(sub, toggle_key, False)):
        # Turning OFF — apply immediately, keep stored minutes for re-enable.
        if context.user_data.get("editing_defaults"):
            from stream_alert_defaults import update_defaults_draft
            from handlers.stream_defaults import show_defaults_editor

            if is_delete:
                update_defaults_draft(
                    context.user_data,
                    delete_previous=False,
                    notify_delete_fail=False,
                    delete_other_alerts=False,
                )
            else:
                update_defaults_draft(context.user_data, pin_message=False)
            await show_defaults_editor(update, context, edit_message=True)
        elif is_delete:
            db.update_subscription(
                sub_id,
                query.from_user.id,
                delete_previous=False,
                notify_delete_fail=False,
                delete_other_alerts=False,
            )
            sub = db.get_subscription(sub_id, query.from_user.id) or sub
            await _reshow_edit_menu_after_toggle(update, context, sub, field)
        else:
            fresh = db.get_subscription(sub_id, query.from_user.id) or sub
            if getattr(fresh, "pinned_message_id", None):
                from handlers.delivery import unpin_subscription_alert

                await unpin_subscription_alert(context.bot, db, fresh)
            db.update_subscription(sub_id, query.from_user.id, pin_message=False)
            sub = db.get_subscription(sub_id, query.from_user.id) or sub
            await _reshow_edit_menu_after_toggle(update, context, sub, field)
        return ConversationHandler.END

    # Turning ON — ask for the minutes value first.
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    _current_edit_section(context, field)
    if is_delete:
        current = _delete_age_current_label(
            getattr(sub, "delete_previous_after_minutes", 2820), lang
        )
        prompt = t(
            "edit_delete_age_prompt",
            lang,
            current=current,
        )
    else:
        current = _pin_unpin_current_label(
            getattr(sub, "pin_unpin_after_minutes", -1), lang
        )
        prompt = t("edit_pin_unpin_prompt", lang, current=current)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        query.from_user.id,
        prompt,
        reply_markup=_edit_step_nav(lang),
        parse_mode=ParseMode.HTML,
    )
    return state


async def _receive_edit_minutes_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE, field: str
) -> int:
    is_delete = field == "delete_old"
    state = EDIT_DELETE_AGE if is_delete else EDIT_PIN_UNPIN
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return state
    if is_delete:
        valid = raw.isdigit()
    else:
        valid = raw == "-1" or raw.isdigit()
    if not valid:
        await update.effective_message.reply_text(
            t(
                "minutes_zero_or_positive_invalid" if is_delete else "minutes_pin_invalid",
                lang,
            )
        )
        return state

    minutes = -1 if raw == "-1" else int(raw)
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        if is_delete:
            update_defaults_draft(
                context.user_data,
                delete_previous=True,
                notify_delete_fail=True,
                delete_other_alerts=False,
                delete_previous_after_minutes=minutes,
            )
        else:
            update_defaults_draft(
                context.user_data,
                pin_message=True,
                pin_unpin_after_minutes=minutes,
            )
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if is_delete:
        ok = db.update_subscription(
            sub_id,
            owner_id,
            delete_previous=True,
            notify_delete_fail=True,
            delete_other_alerts=False,
            delete_previous_after_minutes=minutes,
        )
    else:
        ok = db.update_subscription(
            sub_id,
            owner_id,
            pin_message=True,
            pin_unpin_after_minutes=minutes,
        )
    if not ok:
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def start_edit_delete_age(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    return await _start_edit_minutes_toggle(update, context, "delete_old")


async def receive_edit_delete_age(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    return await _receive_edit_minutes_toggle(update, context, "delete_old")


async def start_edit_pin_unpin(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    return await _start_edit_minutes_toggle(update, context, "pin_message")


async def receive_edit_pin_unpin(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    return await _receive_edit_minutes_toggle(update, context, "pin_message")


async def start_edit_schedule_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
        context.user_data["edit_sub_id"] = 0
        context.user_data["wizard_edit"] = True
        current_label = (
            t("edit_schedule_cancel_current_on", lang)
            if getattr(sub, "notify_on_schedule_cancel", False)
            and (getattr(sub, "schedule_cancel_template", "") or "").strip()
            else t("edit_schedule_cancel_current_off", lang)
        )
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t(
                "edit_schedule_cancel_prompt",
                lang,
                sub_id=0,
                current=current_label,
                placeholders_link=placeholders_link_html(lang),
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_edit_step_nav(lang),
        )
        return EDIT_SCHEDULE_CANCEL

    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or _alert_type_from_sub(sub) != "upcoming":
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END

    async def _reshow(current: Subscription) -> None:
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=current.twitch_username
        )
        section = _current_edit_section(context, "schedule_cancel")
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=current.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                current, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    # Checkbox on → turn off; off → ask for cancel template (Premium).
    if getattr(sub, "notify_on_schedule_cancel", False) and (
        getattr(sub, "schedule_cancel_template", "") or ""
    ).strip():
        db.update_subscription(
            sub_id,
            query.from_user.id,
            notify_on_schedule_cancel=False,
            schedule_cancel_template="",
        )
        current = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow(current)
        return ConversationHandler.END

    if not await prem.has_feature(
        context.bot,
        db,
        query.from_user.id,
        "schedule_cancel",
        channel=sub.twitch_username,
    ):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await send_premium_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="edit_field",
            feature="schedule_cancel",
        )
        return ConversationHandler.END

    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    current_label = (
        t("edit_schedule_cancel_current_on", lang)
        if getattr(sub, "notify_on_schedule_cancel", False)
        and (getattr(sub, "schedule_cancel_template", "") or "").strip()
        else t("edit_schedule_cancel_current_off", lang)
    )
    sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t(
            "edit_schedule_cancel_prompt",
            lang,
            sub_id=sub_num,
            current=current_label,
            placeholders_link=placeholders_link_html(lang),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=_edit_step_nav(lang),
    )
    return EDIT_SCHEDULE_CANCEL


async def receive_edit_schedule_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    plain = (update.effective_message.text or "").strip()
    if is_menu_button(plain):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return EDIT_SCHEDULE_CANCEL

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        if not plain or plain == "0":
            update_defaults_draft(
                context.user_data,
                notify_on_schedule_cancel=False,
                schedule_cancel_template="",
            )
        else:
            update_defaults_draft(
                context.user_data,
                notify_on_schedule_cancel=True,
                schedule_cancel_template=message_text_for_template(
                    update.effective_message
                ),
            )
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not plain or plain == "0":
        ok = db.update_subscription(
            sub_id,
            owner_id,
            notify_on_schedule_cancel=False,
            schedule_cancel_template="",
        )
    else:
        ok = db.update_subscription(
            sub_id,
            owner_id,
            notify_on_schedule_cancel=True,
            schedule_cancel_template=message_text_for_template(
                update.effective_message
            ),
        )
    if not ok:
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


def _collab_enabled(sub: Subscription) -> bool:
    return bool(getattr(sub, "notify_on_collab", False)) and bool(
        (getattr(sub, "collab_message_template", "") or "").strip()
    )


async def start_edit_collab(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]

    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or _alert_type_from_sub(sub) != "live":
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END

    async def _reshow(current: Subscription) -> None:
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=current.twitch_username
        )
        section = _current_edit_section(context, "collab")
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=current.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                current, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    if _collab_enabled(sub):
        await query.answer()
        db.update_subscription(
            sub_id,
            query.from_user.id,
            notify_on_collab=False,
            collab_message_template="",
            collab_edit_previous=False,
        )
        current = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow(current)
        return ConversationHandler.END

    if not await prem.has_feature(
        context.bot,
        db,
        query.from_user.id,
        "advanced_mode",
        channel=sub.twitch_username,
    ):
        from premium_handlers import open_premium_intent_screen

        await query.answer(t("advanced_options_premium_only", lang), show_alert=True)
        await open_premium_intent_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="edit_field",
            feature="advanced_mode",
        )
        return ConversationHandler.END

    await query.answer()
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    await retire_setup_card(context.bot, query, context)
    from handlers.collab import maybe_prompt_collab_oauth

    needs_oauth = await maybe_prompt_collab_oauth(
        context.bot,
        db,
        context.application.bot_data["twitch"],
        query.from_user.id,
        lang,
    )
    if needs_oauth:
        # Auth first; template prompt follows in complete_collab_oauth.
        context.user_data["collab_template_after_oauth"] = True
        return EDIT_COLLAB
    current_label = t("edit_collab_current_off", lang)
    sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
    await context.bot.send_message(
        reply_chat_id(update),
        t(
            "edit_collab_prompt",
            lang,
            sub_id=sub_num,
            current=current_label,
            placeholders_link=placeholders_link_html(lang),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=_edit_step_nav(lang),
    )
    return EDIT_COLLAB


async def receive_edit_collab(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    plain = (update.effective_message.text or "").strip()
    if is_menu_button(plain):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return EDIT_COLLAB

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not plain or plain == "0":
        ok = db.update_subscription(
            sub_id,
            owner_id,
            notify_on_collab=False,
            collab_message_template="",
            collab_edit_previous=False,
        )
        if not ok:
            await update.effective_message.reply_text(t("sub_not_found", lang))
        else:
            await update.effective_message.reply_text(
                t("edit_updated", lang, sub_id=sub_num),
                reply_markup=edit_updated_keyboard(sub_id, lang),
            )
        context.user_data.clear()
        return ConversationHandler.END

    template = message_text_for_template(update.effective_message)
    ok = db.update_subscription(
        sub_id,
        owner_id,
        notify_on_collab=True,
        collab_message_template=template,
        collab_edit_previous=False,
    )
    if not ok:
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END

    from i18n import collab_notify_mode_keyboard

    context.user_data["collab_edit_previous"] = False
    await update.effective_message.reply_text(
        t("edit_collab_notify_mode_prompt", lang, sub_id=sub_num),
        reply_markup=collab_notify_mode_keyboard(lang, edit_previous=False),
    )
    return EDIT_COLLAB_NOTIFY


async def receive_edit_collab_notify(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from i18n import collab_notify_mode_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END
    action = (query.data or "").rsplit(":", 1)[-1]
    if action == "new":
        context.user_data["collab_edit_previous"] = False
    elif action == "edit":
        context.user_data["collab_edit_previous"] = True
    elif action == "next":
        edit_previous = bool(context.user_data.get("collab_edit_previous"))
        db: Database = context.application.bot_data["db"]
        owner_id = query.from_user.id
        sub_num = _owner_sub_number(db, owner_id, int(sub_id))
        if not db.update_subscription(
            int(sub_id),
            owner_id,
            collab_edit_previous=edit_previous,
        ):
            await query.edit_message_text(t("sub_not_found", lang))
            context.user_data.clear()
            return ConversationHandler.END
        sub = db.get_subscription(int(sub_id), owner_id)
        if sub is not None:
            from handlers.collab import (
                ensure_collab_for_subscription,
                maybe_prompt_collab_oauth,
            )

            err_key = ensure_collab_for_subscription(
                db, context.application.bot_data["twitch"], sub
            )
            if err_key == "collab_needs_oauth":
                await maybe_prompt_collab_oauth(
                    context.bot,
                    db,
                    context.application.bot_data["twitch"],
                    owner_id,
                    lang,
                )
            elif err_key == "collab_login_mismatch":
                db.update_subscription(
                    int(sub_id),
                    owner_id,
                    notify_on_collab=False,
                    collab_message_template="",
                    collab_edit_previous=False,
                )
                await query.edit_message_text(t("collab_login_mismatch", lang))
                context.user_data.clear()
                return ConversationHandler.END
            elif err_key:
                await context.bot.send_message(
                    reply_chat_id(update), t(err_key, lang)
                )
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
        context.user_data.clear()
        return ConversationHandler.END
    else:
        return EDIT_COLLAB_NOTIFY
    await query.edit_message_reply_markup(
        reply_markup=collab_notify_mode_keyboard(
            lang,
            edit_previous=bool(context.user_data.get("collab_edit_previous")),
        )
    )
    return EDIT_COLLAB_NOTIFY


async def receive_edit_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    # Defaults editor uses edit_sub_id=0 — must not treat as missing.
    if sub_id is None:
        return ConversationHandler.END

    plain = (update.effective_message.text or "").strip()
    if is_menu_button(plain):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return EDIT_TEMPLATE
    if not plain:
        await update.effective_message.reply_text(t("template_empty", lang))
        return EDIT_TEMPLATE
    template = message_text_for_template(update.effective_message)

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id

    if context.user_data.get("editing_top_donations_template"):
        db: Database = context.application.bot_data["db"]
        owner_id = update.effective_user.id
        if context.user_data.get("editing_defaults"):
            from stream_alert_defaults import update_defaults_draft
            from handlers.stream_defaults import reshow_defaults_after_edit

            update_defaults_draft(
                context.user_data,
                top_donations=True,
                top_donations_template=template,
            )
            return await reshow_defaults_after_edit(update, context, lang)
        sub_num = _owner_sub_number(db, owner_id, sub_id)
        if not db.update_subscription(
            sub_id,
            owner_id,
            top_donations=True,
            top_donations_template=template,
        ):
            await update.effective_message.reply_text(t("sub_not_found", lang))
        else:
            await update.effective_message.reply_text(
                t("edit_updated", lang, sub_id=sub_num),
                reply_markup=edit_updated_keyboard(sub_id, lang),
            )
        context.user_data.clear()
        return ConversationHandler.END

    # Same as wizard receive_template: drop <code> around placeholders/links
    # (and outer wizard-example wrap) before typo offer / save.
    template = strip_code_around_links(template)

    context.user_data["pending_template_preview_disabled"] = _is_link_preview_disabled(
        update.effective_message
    )
    if await _offer_template_typo_fix(update, context, lang, template):
        return TEMPLATE_TYPO_CONFIRM

    if bool(context.user_data.get("manual_template")):
        from handlers.wizard import _go_manual_template_confirm

        context.user_data["pending_manual_edit_template"] = template
        return await _go_manual_template_confirm(update, context, lang)

    return await _save_edit_template(update, context, lang, template)


async def receive_edit_repeat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if context.user_data.get("edit_game_cooldown"):
        from handlers.subscriptions import receive_edit_game_cooldown

        return await receive_edit_game_cooldown(update, context)
    field = context.user_data.get("edit_game_field")
    if field == "tags":
        return await receive_edit_game_tags_text(update, context)
    if field == "viewers":
        return await receive_edit_game_viewers_text(update, context)
    if field == "language":
        return await receive_edit_game_language_text(update, context)

    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return EDIT_REPEAT
    if not raw.isdigit():
        await update.effective_message.reply_text(
            t("minutes_zero_or_positive_invalid", lang)
        )
        return EDIT_REPEAT

    minutes = int(raw)
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        update_defaults_draft(context.user_data, suppress_repeat_minutes=minutes)
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub = db.get_subscription(sub_id, owner_id)
    if sub is not None:
        minutes = prem.suppress_repeat_minutes_for_create(
            twitch_username=sub.twitch_username,
            is_demo=bool(sub.is_demo),
            requested=minutes,
        )
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not db.update_subscription(sub_id, owner_id, suppress_repeat_minutes=minutes):
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def _resolve_chat_ref(bot, ref: str) -> int:
    numeric = chat_ref_to_id(ref)
    if numeric is not None:
        return numeric
    chat = await bot.get_chat(f"@{ref.lstrip('@')}")
    return chat.id


async def _resolve_from_topic_link(bot, link: TelegramTopicLink) -> tuple[int, int]:
    chat_id = await _resolve_chat_ref(bot, link.chat_ref)
    return chat_id, link.thread_id


def _extract_forward_chat(message) -> tuple[int | None, int | None]:
    origin = message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return origin.chat.id, None
    if isinstance(origin, MessageOriginChat):
        return origin.sender_chat.id, message.message_thread_id or None
    # A personal forward (MessageOriginUser / MessageOriginHiddenUser) has no
    # usable destination chat.
    return None, None


def _current_edit_section(context, field: str | None = None) -> str:
    from alert_settings import EDIT_FIELD_SECTION

    if field:
        mapped = EDIT_FIELD_SECTION.get(field)
        if mapped and mapped != "root":
            if context is not None:
                context.user_data["edit_section"] = mapped
            return mapped
    saved = ""
    if context is not None:
        saved = str((context.user_data or {}).get("edit_section") or "")
    if saved in ("message", "when", "look", "other", "root"):
        return saved
    return "root"


def _edit_value_labels(sub: Subscription, lang: str) -> dict[str, str]:
    import custom_buttons as cbtn
    import multistream as ms
    import premium as prem
    from alert_repeats import format_repeat_notify_minutes, parse_repeat_notify_minutes
    from db.models import parse_category_filter

    on = t("edit_val_on", lang)
    off = t("edit_val_off", lang)

    def yn(flag: bool) -> str:
        return on if flag else off

    def mins(value: int, *, zero_key: str) -> str:
        if int(value or 0) <= 0:
            return t(zero_key, lang)
        return t("edit_val_minutes", lang, minutes=int(value))

    cats = parse_category_filter(getattr(sub, "category_filter", "") or "")
    reps = parse_repeat_notify_minutes(getattr(sub, "repeat_notify_minutes", ""))
    buttons = cbtn.parse_custom_buttons(getattr(sub, "custom_buttons", None))
    streams = ms.parse_multistream_channels(getattr(sub, "multistream_channels", None))
    ignore_on = bool((sub.ignore_keywords or "").strip()) or bool(sub.use_global_ignore)
    preview_on = not bool(sub.disable_link_preview)
    return {
        "image": off if not sub.image_file_id else on,
        "strip": yn(bool(sub.strip_name_mentions)),
        "preview": yn(preview_on),
        "custom_buttons": (
            t("edit_val_count", lang, count=len(buttons)) if buttons else off
        ),
        "ignore_keywords": t("edit_val_set", lang) if ignore_on else t("edit_val_none", lang),
        "category_filter": (
            t("edit_val_count", lang, count=len(cats))
            if cats
            else t("edit_val_all", lang)
        ),
        "delay": mins(int(sub.delay_minutes or 0), zero_key="edit_val_now"),
        "end_edit": yn(bool(getattr(sub, "end_edit_live_alert", False))),
        "repeat": mins(
            prem.effective_suppress_repeat_minutes(sub), zero_key="edit_val_off"
        ),
        "repeats": (
            t(
                "edit_val_minutes",
                lang,
                minutes=format_repeat_notify_minutes(reps),
            )
            if reps
            else off
        ),
        "overlap": yn(
            bool(getattr(sub, "block_overlap", False))
            or bool(getattr(sub, "block_repeat_when_last", False))
        ),
        "sched_remind": mins(
            int(sub.schedule_reminder_minutes or 0), zero_key="edit_val_off"
        ),
        "sched_block_reps": yn(
            bool(getattr(sub, "schedule_reminder_block_repeats", False))
        ),
        "schedule_cancel": yn(
            bool(getattr(sub, "notify_on_schedule_cancel", False))
            and bool((getattr(sub, "schedule_cancel_template", "") or "").strip())
        ),
        "multistream": (
            t("edit_val_count", lang, count=len(streams)) if streams else off
        ),
        "collab": yn(
            bool(getattr(sub, "notify_on_collab", False))
            and bool((getattr(sub, "collab_message_template", "") or "").strip())
        ),
        "delete_old": yn(bool(sub.delete_previous)),
        "pin_message": yn(bool(getattr(sub, "pin_message", False))),
        "live_remind": yn(bool(sub.attach_live_remind_button)),
        "top_donations": yn(bool(getattr(sub, "top_donations", False))),
        "apply_defaults": yn(bool(getattr(sub, "use_stream_defaults", False))),
        "dest": dest_label(sub.dest_type, lang),
    }


def _edit_options_for_sub(
    sub: Subscription,
    lang: str,
    *,
    show_advanced: bool,
    db: Database | None = None,
    section: str = "root",
) -> InlineKeyboardMarkup:
    import beta as beta_features
    import custom_buttons as cbtn
    import multistream as ms
    import donationalerts as da

    alert_type = _alert_type_from_sub(sub)
    show_custom_buttons = bool(
        db is not None
        and beta_features.is_enabled(db, sub.owner_id, cbtn.BETA_FEATURE_ID)
    )
    show_live_remind = (
        alert_type == "upcoming"
        and db is not None
        and beta_features.is_enabled(db, sub.owner_id, "live-remind-button")
    )
    show_top_donations = (
        alert_type == "end"
        and db is not None
        and beta_features.is_enabled(db, sub.owner_id, da.BETA_FEATURE_ID)
    )
    import alert_repeats as alert_reps
    import stream_platforms as sp

    external = sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=sub.twitch_user_id,
    )
    show_repeats_overlap = (
        alert_type == "live"
        and db is not None
        and beta_features.is_enabled(db, sub.owner_id, alert_reps.BETA_FEATURE_ID)
    )
    wizard_draft = bool(getattr(sub, "wizard_draft", False))
    markup = edit_options_keyboard(
        sub.id,
        lang,
        dest_type=sub.dest_type,
        delete_previous=sub.delete_previous,
        pin_message=bool(getattr(sub, "pin_message", False)),
        has_image=bool(sub.image_file_id),
        strip_name_mentions=bool(sub.strip_name_mentions),
        attach_chat_button=False,
        attach_live_remind_button=bool(sub.attach_live_remind_button),
        top_donations=bool(getattr(sub, "top_donations", False)),
        disable_link_preview=bool(sub.disable_link_preview),
        schedule_reminder_minutes=int(sub.schedule_reminder_minutes or 0),
        show_link_preview=not bool(sub.image_file_id)
        and template_has_link(sub.message_template or ""),
        schedule_reminder_configured=sub.schedule_reminder_configured,
        schedule_reminder_block_repeats=bool(
            getattr(sub, "schedule_reminder_block_repeats", False)
        ),
        notify_on_category_change=sub.notify_on_category_change,
        notify_on_end=sub.notify_on_end,
        end_edit_live_alert=bool(getattr(sub, "end_edit_live_alert", False)),
        is_upcoming=alert_type == "upcoming",
        show_advanced=show_advanced,
        show_custom_buttons=show_custom_buttons,
        show_live_remind=show_live_remind,
        notify_on_schedule_cancel=bool(
            getattr(sub, "notify_on_schedule_cancel", False)
        )
        and bool((getattr(sub, "schedule_cancel_template", "") or "").strip()),
        show_schedule_cancel=alert_type == "upcoming",
        show_multistream=(not external) and alert_type == "live",
        show_collab=(not external) and alert_type == "live",
        show_chat=False,
        show_categories=not external,
        notify_on_collab=bool(getattr(sub, "notify_on_collab", False))
        and bool((getattr(sub, "collab_message_template", "") or "").strip()),
        show_top_donations=show_top_donations,
        show_repeats_overlap=show_repeats_overlap,
        block_overlap=bool(getattr(sub, "block_overlap", False)),
        block_repeat_when_last=bool(getattr(sub, "block_repeat_when_last", False)),
        button_style=str(getattr(sub, "button_style", "") or ""),
        custom_buttons_count=len(
            cbtn.parse_custom_buttons(getattr(sub, "custom_buttons", None))
        ),
        multistream_count=len(
            ms.parse_multistream_channels(getattr(sub, "multistream_channels", None))
        ),
        use_stream_defaults=bool(getattr(sub, "use_stream_defaults", False)),
        show_apply_defaults=(not external)
        and alert_type in ("live", "end", "category", "upcoming"),
        show_test_alert=(
            False
            if wizard_draft
            else alert_type in ("live", "end", "category", "upcoming")
        ),
        section=section or "root",
        edit_values=_edit_value_labels(sub, lang),
    )
    if not wizard_draft:
        return markup
    # Create-wizard draft: the draft is not enabled until «Завершить
    # редактирование». Silent publish + streamer topic live inside the
    # «Сообщение» section; test + finish stay on the root screen.
    from handlers.delivery import subscription_allows_setup_test

    section = section or "root"
    rows = [list(row) for row in markup.inline_keyboard]
    if section == "message":
        extra: list[list[InlineKeyboardButton]] = []
        if sub.dest_type not in ("discord", "webhook", "max", "vk"):
            silent_mark = "✅ " if sub.disable_notification else "⬜️ "
            extra.append(
                [
                    InlineKeyboardButton(
                        silent_mark + t("advanced_options_silent", lang),
                        callback_data=f"wzsilent:{sub.id}",
                    )
                ]
            )
        if sub.dest_type in ("dm", "unset") and sub.twitch_user_id and db is not None:
            topic = db.get_streamer_topic(sub.owner_id, sub.twitch_user_id)
            topic_mark = "✅ " if topic and topic.get("enabled") else "⬜️ "
            extra.append(
                [
                    InlineKeyboardButton(
                        topic_mark + t("advanced_options_streamer_topic", lang),
                        callback_data=f"wztopic:{sub.id}",
                    )
                ]
            )
        if extra:
            # Above the trailing « Назад» to the editor root.
            rows[-1:-1] = extra
        return InlineKeyboardMarkup(rows)
    if section != "root":
        return markup
    if sub.destination_ready() and subscription_allows_setup_test(sub):
        rows.append(
            [
                InlineKeyboardButton(
                    t("btn_setup_test_alert", lang),
                    callback_data=f"edit_f:{sub.id}:test_alert",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("wizard_draft_finish", lang),
                callback_data=f"wzfinish:{sub.id}",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def _edit_menu_text(
    lang: str,
    *,
    sub_id: int,
    username: str,
    show_advanced: bool,
    section: str = "root",
) -> str:
    from alert_settings import EDIT_SECTION_TITLE_KEY

    if section and section != "root" and section in EDIT_SECTION_TITLE_KEY:
        text = t(
            "edit_sec_menu",
            lang,
            sub_id=sub_id,
            username=html.escape(username),
            section=t(EDIT_SECTION_TITLE_KEY[section], lang),
        )
        desc_key = {
            "message": "edit_sec_message_desc",
            "when": "edit_sec_when_desc",
        }.get(section)
        if desc_key:
            text = f"{text}\n\n{t(desc_key, lang)}"
        return text
    text = t(
        "edit_menu",
        lang,
        sub_id=sub_id,
        username=html.escape(username),
    )
    if not show_advanced:
        text = f"{text}\n\n{t('wizard_simple_mode_note', lang)}"
    return f"{text}\n\n{advanced_options_intro_html(lang)}"


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from handlers.wizard import (
        DEST_EDIT_SNAPSHOT,
        PENDING_MENU_AFTER_CANCEL,
        capture_dest_selection_on_cancel,
        open_pending_menu_after_cancel,
        restore_dest_edit_snapshot,
    )

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    pending_menu = context.user_data.pop(PENDING_MENU_AFTER_CANCEL, None)
    dest_snapshot = context.user_data.pop(DEST_EDIT_SNAPSHOT, None)
    # Before clear: mid channel/group bind → PostHog abandon (user_cancelled).
    capture_dest_selection_on_cancel(context, user_id)
    await retire_setup_ui(context.bot, context)
    context.user_data.clear()
    if dest_snapshot is not None:
        # «Куда слать» was cancelled: keep the previous destination and state.
        try:
            restore_dest_edit_snapshot(
                context.application.bot_data["db"], user_id, dest_snapshot
            )
        except Exception:
            logger.exception("restore dest snapshot failed for %s", user_id)
    # Drop the create/edit conversation before opening the next menu — otherwise
    # list/settings still see an active wizard and reject again.
    if pending_menu:
        conv = context.application.bot_data.get("main_conv")
        if conv is not None:
            try:
                key = conv._get_key(update)
            except Exception:
                key = None
            if key is not None:
                conv._conversations.pop(key, None)
    if update.callback_query:
        await update.callback_query.answer()
        try:
            await retire_setup_card(context.bot, update.callback_query, context)
        except BadRequest:
            pass
    if pending_menu:
        # Cancel wizard and open the menu the user tried to reach mid-setup.
        await context.bot.send_message(
            reply_chat_id(update),
            t("cancelled", lang),
            reply_markup=_menu(lang, user_id),
        )
        nxt = await open_pending_menu_after_cancel(update, context, str(pending_menu))
        if nxt is not None:
            return nxt
        return ConversationHandler.END
    if update.callback_query:
        await context.bot.send_message(
            reply_chat_id(update),
            t("cancelled", lang),
            reply_markup=_menu(lang, user_id),
        )
    else:
        await update.effective_message.reply_text(
            t("cancelled", lang),
            reply_markup=_menu(lang, user_id),
        )
    return ConversationHandler.END


async def orphan_stream_schedule_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """After restart, schedule wizard inline buttons remain while conversation is gone."""
    conv = context.application.bot_data.get("main_conv")
    if conv is not None:
        try:
            key = conv._get_key(update)
        except Exception:
            key = None
        if key is not None and key in conv._conversations:
            return
    await cancel(update, context)


async def _send_feedback_help(
    bot: Any,
    chat_id: int,
    *,
    user_id: int,
    lang: str,
) -> None:
    """Same screen as «❓ Помощь» / ``/feedback`` / ``/help``."""
    from i18n import guide_keyboard

    analytics.capture(user_id, "feedback_opened")
    # One message: guide URL as an inline row; without a URL keep the reply menu.
    guide = guide_keyboard(lang)
    await bot.send_message(
        chat_id,
        t("feedback", lang, user_id=user_id),
        reply_markup=guide or _menu(lang, user_id),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    if guide is not None:
        # Optional sticky refresh; legacy aliases keep old Android labels working.
        await _pulse_reply_keyboard(
            bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
        )


async def report_problem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from config import show_help_button

    if not show_help_button():
        return
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not db.user_exists(user_id):
        await update.effective_message.reply_text(t("please_start", DEFAULT_LOCALE))
        return
    lang = _user_lang(context, user_id)
    await _send_feedback_help(
        context.bot,
        reply_chat_id(update),
        user_id=user_id,
        lang=lang,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """``/help`` — same screen as the «❓ Помощь» button / ``/feedback``."""
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not db.user_exists(user_id):
        await update.effective_message.reply_text(t("please_start", DEFAULT_LOCALE))
        return ConversationHandler.END
    lang = db.get_user_locale(user_id)
    if not lang:
        context.user_data["after_lang"] = "help"
        return await _prompt_language(update)
    await _send_feedback_help(
        context.bot,
        reply_chat_id(update),
        user_id=user_id,
        lang=lang,
    )
    return ConversationHandler.END


async def open_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from i18n import admin_menu_inline

    user_id = update.effective_user.id
    if not _is_admin(user_id):
        return
    lang = _user_lang(context, user_id)
    chat_id = reply_chat_id(update)
    # Inline panel — sticky stays main; optional pulse may refresh labels (Android).
    # In demo: only the Demo button (exit); full admin tools stay hidden.
    demo_on = demo_mode.is_active(user_id)
    await context.bot.send_message(
        chat_id,
        t("demo_on" if demo_on else "menu_admin", lang),
        reply_markup=admin_menu_inline(lang, demo_active=demo_on),
    )
    await _pulse_reply_keyboard(
        context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )


async def on_menu_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline Admin panel actions."""
    from handlers.admin_stats import admin_reload_locales, admin_show_stats
    from handlers.broadcast import open_broadcast_menu
    from handlers.partner import admin_show_withdrawals

    query = update.callback_query
    if not query:
        return
    await query.answer()
    user_id = query.from_user.id
    if not _is_admin(user_id):
        return
    action = (query.data or "").split(":", 1)[-1]
    try:
        await query.edit_message_text("✓")
    except BadRequest:
        pass
    if action == "broadcast":
        await open_broadcast_menu(update, context)
        return
    if action == "stats":
        await admin_show_stats(update, context)
        return
    if action == "subscription":
        await admin_start_subscription_lookup(update, context)
        return
    if action == "reload_locales":
        await admin_reload_locales(update, context)
        return
    if action == "admin_withdrawals":
        await admin_show_withdrawals(update, context)
        return
    if action == "demo":
        await toggle_demo_mode(update, context)


def _ack_menu_bot_settings_then(handler):
    """Conversation entry from Bot settings / Broadcast inline buttons."""

    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE):
        from handlers.settings import _ack_inline_panel

        query = update.callback_query
        if query:
            try:
                await query.answer()
            except BadRequest as exc:
                if not _is_stale_callback_query(exc):
                    raise
            await _ack_inline_panel(query)
        return await handler(update, context)

    return wrapped


async def toggle_demo_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not _is_admin(user_id):
        return
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    context.user_data.clear()
    if demo_mode.is_active(user_id):
        from i18n import admin_menu_inline

        db.delete_demo_subscriptions(user_id)
        demo_mode.restore_user_state(db, user_id)
        demo_mode.deactivate(user_id)
        await update.effective_message.reply_text(
            t("demo_off", lang),
            reply_markup=admin_menu_inline(lang),
        )
        return
    await _enter_demo_mode(update, context, user_id, lang, db)


async def _enter_demo_mode(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    lang: str,
    db: Database,
) -> None:
    demo_mode.capture_user_state(db, user_id)
    db.delete_demo_subscriptions(user_id)
    twitch: TwitchClient = context.application.bot_data["twitch"]
    login = prem.twitch_channel_login() or "marfapr"
    user = await asyncio.to_thread(twitch.get_user, login)
    if user:
        import custom_buttons as cbtn
        from twitch import GAME_COVER_IMAGE_ID

        uid = str(user["id"])
        uname = str(user.get("login") or login).lower()
        # Match admin sub #1 layout; stream button URL expands {username} at delivery.
        stream_buttons = cbtn.dump_custom_buttons(
            [
                {
                    "text": t("demo_seed_stream_btn", lang),
                    "url": "https://www.twitch.tv/{username}",
                }
            ]
        )
        for template_key in ("demo_seed_template", "demo_seed_template_2"):
            db.add_subscription(
                owner_id=user_id,
                twitch_username=uname,
                twitch_user_id=uid,
                message_template=t(template_key, lang),
                dest_type="dm",
                chat_id=user_id,
                thread_id=None,
                disable_link_preview=True,
                strip_name_mentions=True,
                attach_chat_button=False,
                custom_buttons=stream_buttons,
                image_file_id=GAME_COVER_IMAGE_ID,
                image_position="before",
                enabled=True,
                suppress_repeat_minutes=prem.suppress_repeat_minutes_for_create(
                    twitch_username=uname, is_demo=True
                ),
                notify_on_live=True,
                notify_on_end=False,
                is_demo=True,
            )
    from i18n import admin_menu_inline

    demo_mode.activate(user_id)
    await update.effective_message.reply_text(
        t("demo_on", lang),
        reply_markup=admin_menu_inline(lang, demo_active=True),
    )


async def back_to_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    await send_reply_keyboard_menu(
        context.bot,
        reply_chat_id(update),
        t("menu_main", lang),
        _menu(lang, user_id),
        db=db,
        user_id=user_id,
    )


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from handlers.delivery import apply_chat_unreachable, clear_chat_unreachable, clear_user_blocked

    result = update.my_chat_member
    if result is None:
        return
    db: Database = context.application.bot_data["db"]
    chat = result.chat
    status = result.new_chat_member.status

    if chat.type == ChatType.PRIVATE:
        user_id = result.from_user.id
        if status == ChatMemberStatus.BANNED:
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, user_id, source="my_chat_member")
        elif status in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
            clear_user_blocked(db, user_id)
        return

    # Groups / channels: pause alerts until bot is a member again (or test send works).
    chat_id = chat.id
    if status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        apply_chat_unreachable(db, chat_id)
        return
    if status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        clear_chat_unreachable(db, chat_id)
        actor_id = result.from_user.id if result.from_user else None
        try:
            await retry_pending_dest_wait(
                context, chat_id, actor_user_id=actor_id
            )
        except Exception:
            logger.exception(
                "retry_pending_dest_wait failed chat_id=%s", chat_id
            )
        return
    if status == ChatMemberStatus.RESTRICTED:
        member = result.new_chat_member
        can_send = bool(getattr(member, "can_send_messages", True))
        if can_send:
            clear_chat_unreachable(db, chat_id)
            actor_id = result.from_user.id if result.from_user else None
            try:
                await retry_pending_dest_wait(
                    context, chat_id, actor_user_id=actor_id
                )
            except Exception:
                logger.exception(
                    "retry_pending_dest_wait failed chat_id=%s", chat_id
                )
        else:
            apply_chat_unreachable(db, chat_id)

async def open_premium_from_settings(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from config import show_premium_ui
    from premium_handlers import open_premium_menu

    if not show_premium_ui():
        return
    await open_premium_menu(update, context)


async def on_premium_callback_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from premium_handlers import on_premium_callback

    await on_premium_callback(update, context)


async def on_premium_early_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from premium_handlers import on_premium_early

    await on_premium_early(update, context)


async def precheckout_premium_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from premium_handlers import precheckout_premium

    await precheckout_premium(update, context)


async def successful_premium_payment_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from premium_handlers import successful_premium_payment

    await successful_premium_payment(update, context)


async def refunded_premium_payment_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from premium_handlers import refunded_premium_payment

    await refunded_premium_payment(update, context)


async def _on_gift_skip_msg_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import on_gift_skip_msg

    await on_gift_skip_msg(update, context)


async def _on_gift_write_msg_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import on_gift_write_msg

    await on_gift_write_msg(update, context)


async def _on_gift_skip_img_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import on_gift_skip_img

    await on_gift_skip_img(update, context)


async def _on_gift_accept_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import on_gift_accept

    await on_gift_accept(update, context)


async def _on_gift_decline_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import on_gift_decline

    await on_gift_decline(update, context)


async def _gift_wiz_text_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import gift_wiz_text
    from premium_handlers import cancel_reason_wiz_text, promo_wiz_text

    if await cancel_reason_wiz_text(update, context):
        return
    if await promo_wiz_text(update, context):
        return
    await gift_wiz_text(update, context)


async def _gift_wiz_photo_router(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.premium_gift import gift_wiz_photo

    await gift_wiz_photo(update, context)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, Conflict):
        logger.warning(t("conflict_polling", DEFAULT_LOCALE))
        return
    if isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        logger.warning(t("network_transient", DEFAULT_LOCALE, err=err))
        return
    if isinstance(err, BaseException) and _is_unchanged_message_edit(err):
        return
    if isinstance(err, BaseException) and _is_stale_callback_query(err):
        return
    user_id = None
    if isinstance(update, Update) and update.effective_user is not None:
        user_id = update.effective_user.id
    # User blocked the bot (or account gone) while a handler tried to reply —
    # expected Telegram noise, not an app bug. Mark blocked; skip PostHog.
    if isinstance(err, Forbidden):
        from handlers.delivery import _is_user_blocked_error, apply_user_blocked

        if _is_user_blocked_error(err):
            db = context.application.bot_data.get("db")
            if db is not None and user_id is not None:
                apply_user_blocked(db, user_id, source="handler")
            logger.warning("User %s blocked the bot (or deactivated): %s", user_id, err)
            return
    logger.exception(t("unhandled_error", DEFAULT_LOCALE, err=err))
    metrics.record_update_error(
        handler="telegram_error_handler",
        error_type=type(err).__name__ if isinstance(err, BaseException) else "unknown",
    )
    # Name the caller behind a failed Bot API call: job errors carry no update,
    # so without these the rejection cannot be traced to an endpoint or a job.
    analytics.capture_exception(
        err if isinstance(err, BaseException) else None,
        user_id=user_id,
        properties={
            "handler": "telegram_error_handler",
            "telegram_endpoint": getattr(err, "telegram_endpoint", None),
            "job": getattr(getattr(context, "job", None), "name", None),
            **(
                chat_context_properties(update)
                if isinstance(update, Update)
                else {}
            ),
        },
    )
    # Best-effort: stop spinner if the handler crashed before answering.
    if isinstance(update, Update) and update.callback_query is not None:
        try:
            await update.callback_query.answer()
        except Exception:
            pass


def build_application(token: str, db: Database, twitch: TwitchClient) -> Application:
    beta_features.load_manifest()
    async def post_init(application: Application) -> None:
        from chat_webapp import register_chat_webapp
        from config import (
            HOSTKEY_LOGIN_WEBHOOK_SECRET,
            POSTHOG_ISSUE_WEBHOOK_SECRET,
            is_telegram_webhook_mode,
            telegram_webhook_secret,
            telegram_webhook_url,
            twitch_oauth_redirect_uri,
        )
        from health import (
            mark_ready,
            register_eventsub_bridge,
            register_health_probes,
            register_hostkey_login_bridge,
            register_max_bot,
            register_oauth_bridge,
            register_donationalerts_oauth_bridge,
            register_posthog_issue_bridge,
            register_telegram_webhook_bridge,
            register_audio_watch_bridge,
        )
        from stream_capture import purge_stale_on_startup

        purge_stale_on_startup()
        application.bot_data["job_queue"] = application.job_queue
        # Both colors restore work so a new leader resumes without recreate.
        # Restored callbacks and fixed ticks check /data/bot_leader_color.
        await _restore_broadcast_jobs(application)
        from handlers.notifications import restore_pending_alert_jobs
        from handlers.ai_clips import resume_ai_clips_jobs

        restore_pending_alert_jobs(application)
        resume_ai_clips_jobs(application)
        loop = asyncio.get_running_loop()
        register_telegram_webhook_bridge(loop, application)
        register_audio_watch_bridge(loop, application)
        register_chat_webapp(db=db, twitch=twitch)
        register_health_probes(db_ping=db.ping, db=db, twitch=twitch)
        register_max_bot(db)
        try:
            from max_bot import register_comment_notify_bridge

            async def on_max_comment(payload: dict[str, str]) -> None:
                await notify_admins_max_comment(application, payload)

            register_comment_notify_bridge(loop, on_max_comment)
        except Exception:
            logger.exception("Max comment notify bridge failed")
        redirect_uri = twitch_oauth_redirect_uri()
        if redirect_uri:

            async def on_oauth_complete(
                owner_id: int,
                followed: list[dict] | None,
                error: str | None,
                token_info: dict[str, str] | None = None,
            ) -> None:
                await complete_twitch_import(
                    application, owner_id, followed, error, token_info
                )

            register_oauth_bridge(
                loop,
                twitch=twitch,
                redirect_uri=redirect_uri,
                on_complete=on_oauth_complete,
            )

        async def on_donationalerts_oauth_complete(
            owner_id: int,
            error: str | None,
            token_info: dict[str, str] | None = None,
        ) -> None:
            await complete_donationalerts_oauth(
                application, owner_id, error, token_info
            )

        register_donationalerts_oauth_bridge(
            loop, on_complete=on_donationalerts_oauth_complete
        )
        if POSTHOG_ISSUE_WEBHOOK_SECRET:

            async def on_posthog_issue(payload: dict[str, str]) -> None:
                await notify_admins_posthog_issue(application, payload)

            register_posthog_issue_bridge(loop, on_posthog_issue)

        if HOSTKEY_LOGIN_WEBHOOK_SECRET:

            async def on_hostkey_login(payload: dict[str, str]) -> None:
                await notify_admins_hostkey_login(application, payload)

            register_hostkey_login_bridge(loop, on_hostkey_login)

        async def on_eventsub_whisper(event: Any) -> None:
            await notify_whisper_received(application, event)

        async def on_eventsub_guest_star(event: Any) -> None:
            from handlers.collab import notify_collab_guest_live

            await notify_collab_guest_live(application, event)

        async def on_eventsub_channel_follow(event: Any) -> None:
            await notify_follow_monitor_live(application, event)

        async def on_eventsub_revoke(twitch_user_id: str) -> None:
            from handlers.collab import on_collab_eventsub_revoked

            await on_whisper_eventsub_revoked(application, twitch_user_id)
            await on_collab_eventsub_revoked(application, twitch_user_id)
            await on_follow_monitor_eventsub_revoked(application, twitch_user_id)

        register_eventsub_bridge(
            loop,
            on_whisper=on_eventsub_whisper,
            on_revoke=on_eventsub_revoke,
            on_guest_star=on_eventsub_guest_star,
            on_channel_follow=on_eventsub_channel_follow,
        )

        if is_telegram_webhook_mode():
            wh_url = telegram_webhook_url()
            if wh_url:
                try:
                    await application.bot.set_webhook(
                        url=wh_url,
                        secret_token=telegram_webhook_secret(),
                        allowed_updates=[
                            "message",
                            "callback_query",
                            "my_chat_member",
                            "pre_checkout_query",
                        ],
                        drop_pending_updates=False,
                    )
                except Exception:
                    logger.exception("set_webhook failed")

        # Ready only after Application init — avoid deploy cutting over before polling.
        mark_ready()
        from handlers.settings import ensure_stream_chat_menu_buttons_for_all

        async def _bootstrap_max() -> None:
            try:
                from max_bot import bootstrap_max_subscription

                # No proxy probing at startup: with free-proxy autopick the
                # bootstrap is deferred to the first MAX alert send
                # (ensure_max_ready_for_send); a static proxy bootstraps now.
                await asyncio.to_thread(
                    bootstrap_max_subscription, allow_autopick_probe=False
                )
            except Exception:
                logger.exception("Max subscription bootstrap failed")

        asyncio.create_task(_bootstrap_max(), name="max-subscription-bootstrap")

        async def _register_menus_when_leader() -> None:
            # Idle blue/green starts, then deploy recreates it before cutover.
            # Register commands only after this color leads, and stop if drain begins.
            from config import is_job_leader
            from health import is_ready

            while is_ready() and not is_job_leader():
                await asyncio.sleep(1)
            if not is_ready() or not is_job_leader():
                return
            await ensure_stream_chat_menu_buttons_for_all(application.bot, db)
            if not is_ready() or not is_job_leader():
                return
            from handlers.strip_chat_buttons import strip_removed_chat_buttons

            await strip_removed_chat_buttons(application.bot, db)
            if not is_ready() or not is_job_leader():
                return
            await ensure_group_schedule_ephemeral_commands(application.bot)

        asyncio.create_task(
            _register_menus_when_leader(),
            name="stream-chat-menu-buttons",
        )

    async def post_stop(application: Application) -> None:
        from health import mark_not_ready

        mark_not_ready()
        logger.info("post_stop: health marked not ready (draining)")

    async def post_shutdown(application: Application) -> None:
        logger.info("post_shutdown: application shutdown complete")

    from config import DATABASE_PATH, is_telegram_webhook_mode
    from ptb_persistence import build_persistence
    from tracing import traced_application_class

    builder = (
        Application.builder()
        .token(token)
        .connect_timeout(10)
        .read_timeout(20)
        .write_timeout(20)
        .get_updates_read_timeout(30)
        .application_class(traced_application_class())
        .persistence(build_persistence(DATABASE_PATH))
        .post_init(post_init)
        .post_stop(post_stop)
        .post_shutdown(post_shutdown)
    )
    if is_telegram_webhook_mode():
        # Feed updates from health HTTP /telegram/webhook into update_queue.
        builder = builder.updater(None)
    app = builder.build()
    metrics.instrument_update_loop(app)
    from dm_topics import install_dm_topic_ui_hint, install_private_ui_to_general
    from message_fx import install_message_fx

    # Topics = alerts only; menus/wizards/settings always land in General.
    install_private_ui_to_general(db)
    install_message_fx(
        app.bot,
        draft_enabled=lambda uid: db.is_message_draft_enabled(uid),
    )
    install_setup_ui_tracking(app.bot)
    # After message_fx so the hint wrap sees the final General send.
    install_dm_topic_ui_hint(db)
    app.bot_data["db"] = db
    app.bot_data["twitch"] = twitch
    twitch.bind_igdb_db(db)
    apply_stream_poll_snapshot(app.bot_data, db.get_stream_poll_snapshot())
    app.bot_data["twitch_status_fingerprint"] = None
    app.bot_data["twitch_status_alerted_down"] = False
    app.bot_data["cursor_status_fingerprint"] = None
    app.bot_data["cursor_status_alerted_down"] = False
    app.bot_data["sending_broadcasts"] = set()
    app.add_error_handler(error_handler)

    async def track_private_user_interaction(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Record inbound private interaction for yearly inactive-user purge.

        Also persists user messages left in private alert topics (cleared on
        the next alert send or after 47h — Bot API cannot close topics in DMs).
        """
        from dm_topics import note_dm_topic_user_message_from_update

        db_local: Database = context.application.bot_data["db"]
        note_dm_topic_user_message_from_update(update, db_local)
        user = update.effective_user
        if user is None or getattr(user, "is_bot", False) is True:
            return
        handle = (getattr(user, "username", "") or "").strip().lstrip("@")
        if handle:
            # Bot API cannot resolve private users by @username; cache what we see.
            seen = context.application.bot_data.get("seen_usernames")
            if not isinstance(seen, dict):
                seen = {}
                context.application.bot_data["seen_usernames"] = seen
            if seen.get(user.id) != handle.lower():
                db_local.remember_username(user.id, handle)
                seen[user.id] = handle.lower()
        first = (getattr(user, "first_name", "") or "").strip()
        last = (getattr(user, "last_name", "") or "").strip()
        if first or last:
            # Same idea for display names: needed when forwards hide the user id.
            name_key = " ".join(p for p in (first, last) if p).casefold()
            seen_names = context.application.bot_data.get("seen_display_names")
            if not isinstance(seen_names, dict):
                seen_names = {}
                context.application.bot_data["seen_display_names"] = seen_names
            if seen_names.get(user.id) != name_key:
                db_local.remember_display_name(user.id, first, last)
                seen_names[user.id] = name_key
        chat = update.effective_chat
        if chat is None or chat.type != ChatType.PRIVATE:
            return
        if not db_local.user_exists(user.id):
            return
        db_local.touch_user_interaction(user.id)

    app.add_handler(TypeHandler(Update, track_private_user_interaction), group=-3)
    # Channel posts come as edited_channel_post, not edited_message.
    app.add_handler(
        MessageHandler(
            filters.UpdateType.EDITED_MESSAGE
            | filters.UpdateType.EDITED_CHANNEL_POST,
            track_post_edit,
            block=False,
        ),
        group=-1,
    )

    async def reject_group_bot_setup(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if is_private_chat(update):
            return
        # startgroup=bind when bot already in the chat → /start@bot bind (no my_chat_member).
        if await try_handle_group_dest_bind_start(update, context):
            raise ApplicationHandlerStop
        if await handle_group_setup_rejection(update, context):
            raise ApplicationHandlerStop

    app.add_handler(
        MessageHandler(group_setup_menu_filter(), reject_group_bot_setup),
        group=-2,
    )
    app.add_handler(
        CallbackQueryHandler(
            reject_group_bot_setup,
            pattern=GROUP_SETUP_CALLBACK_PATTERN,
            block=False,
        ),
        group=-2,
    )
    app.add_handler(
        CommandHandler(
            list(GROUP_DM_ONLY_COMMANDS),
            reject_group_bot_setup,
            filters=~filters.ChatType.PRIVATE,
        ),
        group=-2,
    )

    # «Ручной шаблон»: the owner's reply to the DM prompt becomes the alert.
    from handlers.manual_alerts import receive_manual_alert_text

    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE
            & (filters.TEXT | filters.PHOTO)
            & ~filters.COMMAND,
            receive_manual_alert_text,
            block=False,
        ),
        group=-2,
    )
    app.add_handler(
        MessageHandler(_btn_filter("feedback"), report_problem),
        group=0,
    )
    app.add_handler(CommandHandler("feedback", report_problem), group=0)
    app.add_handler(CommandHandler("when", when_stream_command), group=0)
    app.add_handler(CommandHandler("day", day_schedule_command), group=0)
    app.add_handler(CommandHandler("week", week_schedule_command), group=0)
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.Regex(WHEN_STREAM_TEXT_RE),
            when_stream_command,
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.Regex(DAY_SCHEDULE_TEXT_RE),
            day_schedule_command,
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.Regex(WEEK_SCHEDULE_TEXT_RE),
            week_schedule_command,
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_schedule_query_callback,
            pattern=r"^schq:(?:list:(when|day|week)|(when|day|week):(\d+))$",
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("manage"), open_subscriptions_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("import_twitch"), start_twitch_import),
        group=0,
    )
    app.add_handler(CommandHandler("import", start_twitch_import), group=0)
    app.add_handler(
        CallbackQueryHandler(cancel_twitch_import, pattern=r"^import_oauth:cancel$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_import_oauth_manual, pattern=r"^import_oauth:manual$"),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("admin"), open_admin_menu),
        group=0,
    )
    app.add_handler(CommandHandler("admin", open_admin_menu), group=0)
    app.add_handler(
        MessageHandler(_btn_filter("demo"), toggle_demo_mode),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("back"), back_to_main_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("list"), list_subscriptions),
        group=0,
    )
    app.add_handler(CommandHandler("list", list_subscriptions), group=0)
    app.add_handler(
        MessageHandler(_btn_filter("cart"), open_cart_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("edit"), edit_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("delete"), delete_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("stats"), admin_show_stats),
        group=0,
    )
    app.add_handler(CommandHandler("stats", admin_show_stats), group=0)
    app.add_handler(
        MessageHandler(_btn_filter("reload_locales"), admin_reload_locales),
        group=0,
    )
    app.add_handler(CommandHandler("reload_locales", admin_reload_locales), group=0)
    app.add_handler(
        MessageHandler(_btn_filter("broadcast"), open_broadcast_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("scheduled_broadcasts"), admin_scheduled_list),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("sent_broadcasts"), admin_sent_list),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_broadcast_feedback, pattern=r"^bcf:(up|down):\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_dm_main_menu, pattern=r"^dm_menu$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_knockads_review, pattern=r"^ka:(ok|no):\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_setup_test_alert, pattern=r"^setup_test:\d+$"),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_sb_edit_pick, pattern=r"^sb_edit:\d+$"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_sb_edit_text_click, pattern=r"^sb_edit_f:\d+:text$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sb_edit_time_click, pattern=r"^sb_edit_f:\d+:time$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sb_sched_callback, pattern=r"^sb_sched:"),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_sb_delete, pattern=r"^sb_delete:\d+$"), group=0)
    app.add_handler(
        ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.PINNED_MESSAGE, delete_bot_pin_service_message
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.FORUM_TOPIC_REOPENED
            | filters.StatusUpdate.FORUM_TOPIC_CLOSED,
            delete_bot_topic_toggle_service_message,
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("alert_history"), show_alert_history),
        group=0,
    )
    app.add_handler(CommandHandler("history", show_alert_history), group=0)
    app.add_handler(
        CallbackQueryHandler(
            on_alert_history_page, pattern=r"^alert_history:page:\d+$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_alert_history_noop, pattern=r"^alert_history:noop$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_alert_history_more, pattern=r"^alert_history:more$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_alert_history_menu, pattern=r"^alert_history:menu$"),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("settings"), open_settings_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("bot_settings"), open_bot_settings_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("back_bot_settings"), open_bot_settings_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("topics_support"), open_topics_support_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("team_work"), open_chat_team_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("other"), open_other_menu),
        group=0,
    )
    app.add_handler(CommandHandler("other", open_other_menu), group=0)
    app.add_handler(CommandHandler("etc", open_other_menu), group=0)
    app.add_handler(
        MessageHandler(_btn_filter("chat"), open_stream_chat),
        group=0,
    )
    app.add_handler(CommandHandler("chat", open_stream_chat), group=0)
    app.add_handler(
        MessageHandler(_btn_filter("premium"), open_premium_from_settings),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("auth_tokens"), open_auth_tokens_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            _btn_filter("auth_tokens_revoke_twitch"), on_auth_tokens_revoke_twitch
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            _btn_filter("auth_tokens_revoke_donationalerts"),
            on_auth_tokens_revoke_donationalerts,
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("partner"), open_partner_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("partner_stats"), partner_show_stats),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("partner_link"), partner_show_link),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("partner_withdraw"), partner_request_withdraw),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("partner_withdrawals"), partner_show_withdrawals),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("back_settings"), open_settings_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("admin_withdrawals"), admin_show_withdrawals),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_referral_withdrawal_action, pattern=r"^ref_wd:(paid|reject):\d+$"
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("sync_subs"), open_sync_settings),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            _btn_filter("default_alert_settings"), open_stream_defaults_editor
        ),
        group=0,
    )
    app.add_handler(CommandHandler("settings", open_settings_menu), group=0)
    app.add_handler(
        CallbackQueryHandler(on_import_mode_once, pattern=r"^import_mode:once$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sync_disable, pattern=r"^sync:disable$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sync_now, pattern=r"^sync:now$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sync_unfollow_answer, pattern=r"^sync_unfollow:(yes|no)$"),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("sys_notifications"), open_sys_notifications_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("whisper_alerts"), open_whisper_alerts_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("follow_monitor"), open_follow_monitor_menu),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("ai_clips"), start_ai_clips),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("channel_stats"), start_channel_stats),
        group=0,
    )
    from handlers.audio_watch import on_audio_watch_callback, open_audio_watch

    app.add_handler(
        MessageHandler(_btn_filter("audio_watch"), open_audio_watch),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_audio_watch_callback,
            pattern=r"^audio_watch:(toggle|rotate|back)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_ai_clips_callback,
            pattern=r"^ai_clips:(cancel|status|auto|back|compile|compile_period:(24h|7d|30d)|rerun:.+|vod:.+|page:\d+|clips_page:\d+)$",
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(_btn_filter("beta_mode"), open_beta_mode_menu),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_whisper_alerts_toggle, pattern=r"^whisper_alerts:toggle$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_follow_monitor_toggle, pattern=r"^follow_monitor:toggle$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_follow_monitor_notify_toggle,
            pattern=r"^follow_monitor:notify:(follow|unfollow|live)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_follow_monitor_list,
            pattern=r"^follow_monitor:list:(current|new_unfollow|new|unfollow)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_follow_monitor_page,
            pattern=r"^follow_monitor:page:(current|new_unfollow|new|unfollow):\d+$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_follow_monitor_noop, pattern=r"^follow_monitor:noop$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_follow_monitor_back, pattern=r"^follow_monitor:back$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_beta_toggle, pattern=r"^beta:toggle:[\w.-]+$"),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_sys_updates_toggle, pattern=r"^sys_updates:toggle$"), group=0)
    app.add_handler(
        CallbackQueryHandler(
            on_topics_toggle, pattern=r"^topics:(intro_)?toggle$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_topics_delete_choice,
            pattern=r"^topics:(intro_)?delete_(yes|no)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_other,
            pattern=r"^menu_other:(follow_monitor|ai_clips|whisper_alerts|chat|channel_stats|audio_watch)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_menu_subs_cart, pattern=r"^menu_subs:cart$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_menu_subs_delete, pattern=r"^menu_subs:delete$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_settings,
            pattern=r"^menu_settings:(premium|sync_subs|bot_settings|beta_mode|sys_notifications|partner)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_admin,
            pattern=r"^menu_admin:(broadcast|stats|subscription|reload_locales|admin_withdrawals|demo)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_bot_settings,
            pattern=r"^menu_bot_settings:(back|show|auth_tokens|topics_support|default_alert_settings)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_chat_team_callback,
            pattern=r"^(menu_bot_settings:team|chat_team:(chats|chat_back|chat:-?\d+|del:-?\d+:\d+|pick:\d+))$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_auth,
            pattern=r"^menu_auth:(back|revoke_twitch|revoke_donationalerts)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_partner,
            pattern=r"^menu_partner:(back|stats|link|withdraw|withdrawals)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_menu_broadcast,
            pattern=r"^menu_broadcast:(back|scheduled_broadcasts|sent_broadcasts|sent_more:\d+)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sys_availability_toggle, pattern=r"^sys_availability:toggle$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sys_other_toggle, pattern=r"^sys_other:toggle$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sys_promo_toggle, pattern=r"^sys_promo:toggle$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sys_sync_toggle, pattern=r"^sys_sync:toggle$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_sys_beta_toggle, pattern=r"^sys_beta:toggle$"),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_toggle, pattern=r"^toggle:"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_alert_pause, pattern=r"^alert_pause:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_premium_callback_router,
            pattern=r"^premium:(pay|month|year|life|cancel|cancel_feat:.+|cancel_channel:.+|cancel_reason:.+|owned|refund|refund_pick:.+|refund_yes:.+|refund_no:.+|marfapr|marfapr_check|marfapr_sub|channel|channel_confirm|channel_pay|trial|trial_confirm|trial_offer_dismiss|get_free|label|label_toggle|features|feat_back|feat_pay|feat_toggle:.+|gift|gift_month|gift_year|gift_life|promo_skip|promo_enter|promo_cancel|restore_pay)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_premium_early_router, pattern=r"^premium_early:(continue|back)$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            _on_gift_skip_msg_router, pattern=r"^premium:gift_skip_msg$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            _on_gift_write_msg_router, pattern=r"^premium:gift_write_msg$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            _on_gift_skip_img_router, pattern=r"^premium:gift_skip_img$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            _on_gift_accept_router, pattern=r"^gift_accept:[A-Za-z0-9_-]+$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(_on_gift_decline_router, pattern=r"^gift_decline$"),
        group=0,
    )
    app.add_handler(
        PreCheckoutQueryHandler(precheckout_premium_router),
        group=0,
    )
    app.add_handler(
        MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_premium_payment_router),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.REFUNDED_PAYMENT, refunded_premium_payment_router
        ),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_enable_all, pattern=r"^enable_all$"), group=0)
    app.add_handler(CallbackQueryHandler(on_import_enable, pattern=r"^imp_en:\d+$"), group=0)
    app.add_handler(CallbackQueryHandler(on_delete_sel, pattern=r"^delete_sel:\d+$"), group=0)
    app.add_handler(CallbackQueryHandler(on_delete_all, pattern=r"^delete_all$"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_delete_all_confirm, pattern=r"^delete_all:(yes|no)$"),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_delete_go, pattern=r"^delete_go$"), group=0)
    app.add_handler(CallbackQueryHandler(on_delete_clear, pattern=r"^delete_clear$"), group=0)
    app.add_handler(CallbackQueryHandler(on_delete_type, pattern=r"^delete_type:\w+$"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_list_delete, pattern=r"^list_del:\d+$"), group=0
    )
    app.add_handler(
        CallbackQueryHandler(
            on_list_delete_confirm, pattern=r"^list_del_(ok|no):\d+$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delete_cart_open, pattern=r"^delete_cart_open$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delete_cart_type, pattern=r"^delete_cart_type:\w+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delete_cart_sel, pattern=r"^delete_cart_sel:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delete_cart_restore_go, pattern=r"^delete_cart_restore_go$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delete_cart_clear, pattern=r"^delete_cart_clear$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delete_cart_page, pattern=r"^delete_cart_page:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_delete_cart_page_noop, pattern=r"^delete_cart_page:noop$"
        ),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_watch_again, pattern=r"^watch:again$"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_watch_create_alerts, pattern=r"^watch:create_alerts$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            receive_watch_delivery_from_suggest, pattern=r"^watch_delivery:"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_category_watch_digest_more, pattern=r"^cw_digest:more:\d+$"
        ),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(schedule_save_token_callback, pattern=r"^sched_save_token:"), group=0)
    app.add_handler(CallbackQueryHandler(on_list_type, pattern=r"^list_type:\w+$"), group=0)
    app.add_handler(CallbackQueryHandler(on_list_page, pattern=r"^list_page:\d+$"), group=0)
    app.add_handler(CallbackQueryHandler(on_list_page_noop, pattern=r"^list_page:noop$"), group=0)
    app.add_handler(
        CallbackQueryHandler(
            dm_only_conv_entry(on_edit_section),
            pattern=r"^edit_sec:\d+:(root|message|when|look|other)$",
        ),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_edit_type, pattern=r"^edit_type:\w+$"), group=0)
    app.add_handler(CallbackQueryHandler(on_edit_page, pattern=r"^edit_page:\d+$"), group=0)
    app.add_handler(CallbackQueryHandler(on_edit_page_noop, pattern=r"^edit_page:noop$"), group=0)
    app.add_handler(CallbackQueryHandler(on_delete_page, pattern=r"^delete_page:\d+$"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_delete_page_noop, pattern=r"^delete_page:noop$"), group=0
    )
    app.add_handler(
        CallbackQueryHandler(on_share_show, pattern=r"^share_show:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_share_accept, pattern=r"^share_accept:[A-Za-z0-9_-]+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_share_dup_edit, pattern=r"^share_dup:edit:\d+$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_share_dup_continue,
            pattern=r"^share_dup:continue:[A-Za-z0-9_-]+$",
        ),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(on_share_decline, pattern=r"^share_decline$"), group=0)
    app.add_handler(
        CallbackQueryHandler(on_alert_dup_edit, pattern=r"^alert_dup:edit:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_alert_dup_continue, pattern=r"^alert_dup:continue$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_release_find_streams, pattern=r"^rel:streams:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_release_delete, pattern=r"^rel:del:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_twitch_link_decline, pattern=r"^twitch_link:decline$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_change_type_click,
            pattern=r"^edit_f:\d+:change_type$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_edit_copy_click, pattern=r"^edit_f:\d+:copy$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_copy_change_click,
            pattern=r"^edit_f:\d+:copy_change$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_test_alert_click,
            pattern=r"^edit_f:\d+:test_alert$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_type_pick,
            pattern=r"^edit_type_pick:(change|copy):\d+:(live|category|upcoming|end)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_type_pick_cancel,
            pattern=r"^edit_type_pick_cancel:(change|copy):\d+$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_welcome_demo_enable, pattern=r"^welcome_en:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_welcome_demo_offer_yes, pattern=r"^welcome_offer:yes$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_welcome_demo_offer_no, pattern=r"^welcome_offer:no$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_welcome_demo_delete, pattern=r"^welcome_del:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_delivery_fail_delete, pattern=r"^delivery_fail_del:\d+$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_stored_template_typo_fix, pattern=r"^stored_typo_fix:[01]$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_bool_menu,
            pattern=r"^edit_f:\d+:(preview|strip|live_remind|sched_block_reps|end_edit|defaults_locked|apply_defaults)$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_edit_game_mature, pattern=r"^edit_g:\d+:mature$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(on_edit_game_delivery, pattern=r"^edit_g:\d+:delivery$"),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_wizard_draft_silent,
            pattern=r"^wzsilent:\d+$",
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            on_edit_set,
            pattern=r"^edit_set:\d+:(delete_old|preview):[01]$",
        ),
        group=0,
    )

    _wiz_cancel = MessageHandler(_btn_filter("wizard_cancel"), cancel)
    _wiz_back = MessageHandler(_btn_filter("wizard_back"), wizard_back)
    _wiz_cancel_cb = CallbackQueryHandler(cancel, pattern=r"^wizard_nav:cancel$")
    _wiz_back_cb = CallbackQueryHandler(wizard_back, pattern=r"^wizard_nav:back$")

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", dm_only_conv_entry(start)),
            CommandHandler("help", dm_only_conv_entry(help_command)),
            CommandHandler("schedule", dm_only_conv_entry(start_stream_schedule)),
            CommandHandler("new", dm_only_conv_entry(start_new_subscription)),
            MessageHandler(_btn_filter("new"), dm_only_conv_entry(start_new_subscription)),
            CallbackQueryHandler(
                dm_only_conv_entry(start_drops_from_digest),
                pattern=r"^drops_digest:open$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_twitch_link_start),
                pattern=r"^twitch_link:start:(?:team/[a-zA-Z0-9_]{1,50}|[a-zA-Z0-9_]{4,25})$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_welcome_demo_offer_new),
                pattern=r"^welcome_offer:new$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_wizard_draft_remind_go),
                pattern=r"^wizard_draft_remind:go$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_welcome_start_new),
                pattern=r"^welcome_start:new$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_welcome_start_help),
                pattern=r"^welcome_start:help$",
            ),
            MessageHandler(
                _btn_filter("watch"), dm_only_conv_entry(start_watch_lucky)
            ),
            MessageHandler(
                _btn_filter("game_info"), dm_only_conv_entry(start_game_info)
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_release_from_game_remind),
                pattern=r"^ginfo:remind:\d+$",
            ),
            MessageHandler(
                _btn_filter("create_schedule"), dm_only_conv_entry(start_stream_schedule)
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_menu_other_conv_entry),
                pattern=r"^menu_other:(create_schedule|watch|game_info|vod_proxy)$",
            ),
            MessageHandler(
                _btn_filter("language"), dm_only_conv_entry(start_language_change)
            ),
            MessageHandler(
                _btn_filter("ignored_words"), dm_only_conv_entry(start_ignored_words)
            ),
            MessageHandler(
                _btn_filter("pause_notifications"),
                dm_only_conv_entry(start_pause_notifications),
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_pause_from_menu_subs),
                pattern=r"^menu_subs:pause$",
            ),
            MessageHandler(
                _btn_filter("broadcast_new"), dm_only_conv_entry(admin_broadcast_start)
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(_ack_menu_bot_settings_then(start_language_change)),
                pattern=r"^menu_bot_settings:language$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(_ack_menu_bot_settings_then(start_ignored_words)),
                pattern=r"^menu_bot_settings:ignored_words$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_chat_team_new_subscription),
                pattern=r"^chat_team:new$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(_ack_menu_bot_settings_then(admin_broadcast_start)),
                pattern=r"^menu_broadcast:broadcast_new$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_import_mode_sync), pattern=r"^import_mode:sync$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_sync_change_period), pattern=r"^sync:period$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_defedit_callback),
                pattern=r"^defedit:0:(save|cancel|template|image|image_del|strip|ignore_keywords|category_filter|delay|repeat|delete_old|pin_message|custom_buttons|live_remind|top_donations|preview|sched_remind|schedule_cancel|multistream)$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_template), pattern=r"^edit_f:\d+:template$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_manual_template_setup),
                pattern=r"^mtfix:\d+$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_top_donations),
                pattern=r"^edit_f:\d+:top_donations$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_image), pattern=r"^edit_f:\d+:image$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(delete_edit_image), pattern=r"^edit_f:\d+:image_del$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_ignore_keywords),
                pattern=r"^edit_f:\d+:ignore_keywords$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_category_filter),
                pattern=r"^edit_f:\d+:category_filter$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_custom_buttons),
                pattern=r"^edit_f:\d+:custom_buttons$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_multistream),
                pattern=r"^edit_f:\d+:multistream$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_dest), pattern=r"^edit_f:\d+:dest$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_delete_age),
                pattern=r"^edit_f:\d+:delete_old$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_pin_unpin),
                pattern=r"^edit_f:\d+:pin_message$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_delay), pattern=r"^edit_f:\d+:delay$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_schedule_reminder),
                pattern=r"^edit_f:\d+:sched_remind$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_schedule_cancel),
                pattern=r"^edit_f:\d+:schedule_cancel$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_collab),
                pattern=r"^edit_f:\d+:collab$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_repeat_mute),
                pattern=r"^edit_f:\d+:repeat$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_repeats),
                pattern=r"^edit_f:\d+:repeats$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_overlap),
                pattern=r"^edit_f:\d+:overlap$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_edit_pick), pattern=r"^edit:\d+$"
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_wizard_draft_finish),
                pattern=r"^wzfinish:\d+$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_wizard_draft_topic),
                pattern=r"^wztopic:\d+$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_game_field),
                pattern=r"^edit_g:\d+:(tags|viewers|language|cooldown)$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_release_days),
                pattern=r"^edit_r:\d+:days$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_release_platforms),
                pattern=r"^edit_r:\d+:platforms$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_giveaway_watch_wizard),
                pattern=r"^gv:watch$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_steam_import_release),
                pattern=r"^rel:steam$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_steam_import_giveaway),
                pattern=r"^gv:steam$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(on_list_steam_sync_toggle),
                pattern=r"^list_steam_sync:toggle$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_giveaway_watch_platforms),
                pattern=r"^edit_gw:\d+:platforms$",
            ),
            CallbackQueryHandler(
                dm_only_conv_entry(start_edit_giveaway_watch_discount),
                pattern=r"^edit_gw:\d+:discount$",
            ),
        ],
        states={
            LANG_SELECT: [
                CallbackQueryHandler(cancel, pattern=r"^lang:cancel$"),
                CallbackQueryHandler(receive_language, pattern=r"^lang:(en|ru|uk|it|es)$"),
            ],
            ALERT_TYPE: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^alert_type:cancel$"),
                CallbackQueryHandler(
                    alert_type_open_other, pattern=r"^alert_type:other$"
                ),
                CallbackQueryHandler(
                    receive_new_sub_other,
                    pattern=r"^new_sub_other:(back|follow_monitor|ai_clips|whisper_alerts|create_schedule|watch|chat|game_info|channel_stats|vod_proxy|audio_watch)$",
                ),
                CallbackQueryHandler(
                    start_ai_subscription, pattern=r"^alert_type:ai$"
                ),
                CallbackQueryHandler(
                    receive_alert_type,
                    pattern=r"^alert_type:(live|category|upcoming|end|drops|game|release|giveaways)$",
                ),
            ],
            AI_SUB_PROMPT: [
                _wiz_cancel,
                _wiz_back,
                _wiz_cancel_cb,
                _wiz_back_cb,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_ai_subscription_text
                ),
            ],
            AI_SUB_CONFIRM: [
                _wiz_cancel,
                _wiz_back,
                _wiz_cancel_cb,
                _wiz_back_cb,
                CallbackQueryHandler(
                    receive_ai_subscription_callback,
                    pattern=r"^ai_sub:(confirm|retry|cancel)$",
                ),
            ],
            PREMIUM_GATE: [
                _wiz_cancel,
                CallbackQueryHandler(
                    on_premium_gate, pattern=r"^premium_gate:(get|skip|cancel|buy_feat)$"
                ),
            ],
            CHANNEL: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_drops_game_callback,
                    pattern=r"^drops_camp:(?:pick:\d+|page:\d+|noop|cancel)$",
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_channel),
            ],
            CHANNEL_DUP: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_channel_dup, pattern=r"^dup:(edit:\d+|continue)$"
                ),
            ],
            DRAFT_RESUME: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_draft_resume,
                    pattern=r"^draft_resume:(edit:\d+|continue)$",
                ),
            ],
            TEMPLATE: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_strip_name_toggle, pattern=r"^strip_name:(toggle|back|cancel)$"
                ),
                CallbackQueryHandler(
                    receive_manual_template_toggle,
                    pattern=r"^manual_tpl:(toggle|next|go|back)$",
                ),
                CallbackQueryHandler(
                    receive_end_stream_stats_toggle,
                    pattern=r"^end_stats:toggle$",
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_template),
            ],
            MANUAL_TEMPLATE_CONFIRM: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_manual_template_toggle,
                    pattern=r"^manual_tpl:(toggle|next|go|back)$",
                ),
            ],
            TEMPLATE_TYPO_CONFIRM: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_template_typo_confirm, pattern=r"^template_typo:[01]$"),
            ],
            TEMPLATE_LINK: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_template_link, pattern=r"^template_link:(add|back|next)$"
                ),
            ],
            IMAGE_ASK: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_image_ask, pattern=r"^image_ask:(add|next|skip|delete|keep|back|game_cover|ai_image|stream_preview|stream_video_preview|stream_file_video_preview)$"
                ),
            ],
            IMAGE_UPLOAD: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.PHOTO
                    | filters.ANIMATION
                    | filters.Document.GIF
                    | filters.Document.FileExtension("gif"),
                    receive_image_upload,
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_image_upload),
            ],
            IMAGE_POSITION: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_image_position, pattern=r"^image_pos:(before|after)$"),
            ],
            ADVANCED_OPTIONS: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_advanced_options_section,
                    pattern=r"^advopt:section:advanced$",
                ),
                CallbackQueryHandler(
                    receive_advanced_options_toggle,
                    pattern=r"^advopt:toggle:(image|strip|ignore|categories|delay|end_edit|repeat|repeats|overlap|delete|pin|buttons|chat|live_remind|top_donations|preview|schedule_block_repeats|schedule_cancel|multistream|collab|streamer_topic|silent|apply_defaults)$",
                ),
                CallbackQueryHandler(on_advopt_locked, pattern=r"^advopt:locked$"),
                CallbackQueryHandler(
                    receive_advanced_options_next, pattern=r"^advopt:next$"
                ),
            ],
            TOP_DONATIONS_TEMPLATE: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_top_donations_template
                ),
            ],
            COLLAB_TEMPLATE: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_collab_template
                ),
            ],
            COLLAB_NOTIFY_MODE: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_collab_notify_mode,
                    pattern=r"^collab_notify:(toggle:new|toggle:edit|next)$",
                ),
            ],
            CUSTOM_BUTTONS: [
                CallbackQueryHandler(
                    receive_wizard_custom_buttons_callback,
                    pattern=r"^cbtn:",
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_wizard_custom_buttons_text
                ),
            ],
            MULTISTREAM: [
                CallbackQueryHandler(
                    receive_wizard_multistream_callback,
                    pattern=r"^ms:(done|clear|skip|back)$",
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_wizard_multistream_text
                ),
            ],
            CATEGORY_FILTER: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_category_filter_callback, pattern=r"^catfilt:"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_category_filter_text
                ),
            ],
            IGNORE_KEYWORDS: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_ignore_keywords_global_toggle,
                    pattern=r"^ignore_keywords:global_toggle$",
                ),
                CallbackQueryHandler(
                    receive_ignore_keywords_skip, pattern=r"^ignore_keywords:skip$"
                ),
                CallbackQueryHandler(
                    receive_ignore_keywords_back, pattern=r"^ignore_keywords:back$"
                ),
                CallbackQueryHandler(
                    start_ignore_igdb, pattern=r"^ignored_words:igdb$"
                ),
                CallbackQueryHandler(
                    start_ignore_igdb_delete, pattern=r"^ignored_words:igdb_del$"
                ),
                CallbackQueryHandler(cancel, pattern=r"^ignore_keywords:cancel$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_ignore_keywords),
            ],
            GLOBAL_IGNORE_KEYWORDS: [
                CallbackQueryHandler(
                    receive_ignored_words_clear, pattern=r"^ignored_words:clear$"
                ),
                CallbackQueryHandler(
                    start_ignore_igdb, pattern=r"^ignored_words:igdb$"
                ),
                CallbackQueryHandler(
                    start_ignore_igdb_delete, pattern=r"^ignored_words:igdb_del$"
                ),
                CallbackQueryHandler(
                    receive_ignored_words_cancel, pattern=r"^ignored_words:cancel$"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_ignored_words),
            ],
            GLOBAL_IGNORE_IGDB: [
                CallbackQueryHandler(
                    receive_ignore_igdb_callback, pattern=r"^ignore_igdb:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_ignore_igdb_text),
            ],
            GLOBAL_IGNORE_IGDB_DELETE: [
                CallbackQueryHandler(
                    receive_ignore_igdb_delete_callback, pattern=r"^ignore_igdb_del:"
                ),
            ],
            LINK_PREVIEW: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_link_preview, pattern=r"^link_preview:"),
            ],
            DELAY_SEND: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_delay_send, pattern=r"^delay_send:"),
            ],
            DELAY_MINUTES: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_delay_minutes),
            ],
            REPEAT_ALLOW: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_repeat_allow, pattern=r"^repeat:"),
            ],
            REPEAT_MUTE_MINUTES: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_repeat_mute_minutes),
            ],
            REPEATS_MINUTES: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_repeats_minutes),
            ],
            OVERLAP_OPTIONS: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_overlap_options,
                    pattern=r"^overlap_opt:(toggle:block|toggle:block_repeats|next)$",
                ),
            ],
            SCHEDULE_REMINDER_ASK: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_schedule_reminder_ask, pattern=r"^sched_remind:"
                ),
            ],
            SCHEDULE_REMINDER_MINUTES: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_schedule_reminder_minutes
                ),
            ],
            SCHEDULE_CANCEL_TEMPLATE: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_schedule_cancel_template
                ),
            ],
            EDIT_TEMPLATE: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_strip_name_toggle, pattern=r"^strip_name:(toggle|back|cancel)$"
                ),
                CallbackQueryHandler(
                    receive_manual_template_toggle,
                    pattern=r"^manual_tpl:(toggle|next|go|back)$",
                ),
                CallbackQueryHandler(
                    receive_end_stream_stats_toggle,
                    pattern=r"^end_stats:toggle$",
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_template),
            ],
            EDIT_IGNORE_KEYWORDS: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^ignore_keywords:back$"
                ),
                CallbackQueryHandler(
                    receive_ignore_keywords_global_toggle,
                    pattern=r"^ignore_keywords:global_toggle$",
                ),
                CallbackQueryHandler(
                    receive_edit_ignore_keywords_skip,
                    pattern=r"^ignore_keywords:(skip|clear)$",
                ),
                CallbackQueryHandler(
                    start_ignore_igdb, pattern=r"^ignored_words:igdb$"
                ),
                CallbackQueryHandler(
                    start_ignore_igdb_delete, pattern=r"^ignored_words:igdb_del$"
                ),
                CallbackQueryHandler(cancel, pattern=r"^ignore_keywords:cancel$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_ignore_keywords),
            ],
            EDIT_CATEGORY_FILTER: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_edit_category_filter_callback, pattern=r"^catfilt:"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_category_filter_text
                ),
            ],
            EDIT_DELAY: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_delay),
            ],
            EDIT_REPEAT: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                CallbackQueryHandler(
                    receive_edit_game_tags_callback, pattern=r"^watch_tags:"
                ),
                CallbackQueryHandler(
                    receive_edit_game_viewers_callback, pattern=r"^watch_viewers:"
                ),
                CallbackQueryHandler(
                    receive_edit_game_language_callback, pattern=r"^watch_lang:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_repeat),
            ],
            EDIT_REPEATS: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_repeats),
            ],
            EDIT_OVERLAP: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_edit_overlap,
                    pattern=r"^overlap_opt:(toggle:block|toggle:block_repeats|next)$",
                ),
            ],
            EDIT_DELETE_AGE: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_delete_age
                ),
            ],
            EDIT_PIN_UNPIN: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_pin_unpin
                ),
            ],
            EDIT_SCHEDULE_REMINDER: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_schedule_reminder
                ),
            ],
            EDIT_SCHEDULE_CANCEL: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_schedule_cancel
                ),
            ],
            EDIT_COLLAB: [
                _wiz_cancel,
                _wiz_cancel_cb,
                CallbackQueryHandler(
                    receive_edit_nav_back, pattern=r"^edit_nav:back$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_collab
                ),
            ],
            EDIT_COLLAB_NOTIFY: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_edit_collab_notify,
                    pattern=r"^collab_notify:(toggle:new|toggle:edit|next)$",
                ),
            ],
            EDIT_CUSTOM_BUTTONS: [
                CallbackQueryHandler(
                    receive_edit_custom_buttons_callback,
                    pattern=r"^cbtn:",
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_custom_buttons_text
                ),
            ],
            EDIT_MULTISTREAM: [
                CallbackQueryHandler(
                    receive_edit_multistream_callback,
                    pattern=r"^ms:(done|clear|skip|back)$",
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_edit_multistream_text
                ),
            ],
            DEST_TYPE: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_dest_type,
                    pattern=r"^dest:(dm|chat|channel|group|discord|max|vk|webhook|skip|continue|silent|silent_back|silent_continue)$",
                ),
            ],
            DEST_STREAMER_TOPIC: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_dest_streamer_topic,
                    pattern=r"^dest_topic:(toggle|icon|icon_skip|done|back|delete_yes|delete_no)$",
                ),
            ],
            DEST_STREAMER_TOPIC_ICON: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    receive_dest_streamer_topic,
                    pattern=r"^dest_topic:icon_skip$",
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_dest_streamer_topic_icon
                ),
            ],
            DEST_CHAT: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(
                    open_dest_request_chat, pattern=r"^dest_req:pick$"
                ),
                # After startgroup/my_chat_member bind, delete-old prompt may show while
                # ConversationHandler is still DEST_CHAT — accept Yes/No here too.
                CallbackQueryHandler(receive_delete_old, pattern=r"^delete_old:"),
                MessageHandler(
                    filters.StatusUpdate.CHAT_SHARED, receive_dest_chat_shared
                ),
                MessageHandler(filters.TEXT | filters.FORWARDED, receive_dest_chat),
            ],
            DELETE_OLD: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_delete_old, pattern=r"^delete_old:"),
            ],
            DELETE_AGE_MINUTES: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_wizard_delete_age_minutes,
                ),
            ],
            PIN_UNPIN_MINUTES: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_wizard_pin_unpin_minutes,
                ),
            ],
            DELETE_FAIL_NOTIFY: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(receive_delete_fail_notify, pattern=r"^delete_fail:"),
            ],
            SCHEDULE_LIVE_ASK: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_schedule_live_add, pattern=r"^sched_live:"
                ),
            ],
            ADMIN_MSG_TYPE: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^admin_type:cancel$"),
                CallbackQueryHandler(admin_select_type, pattern=r"^admin_type:"),
            ],
            ADMIN_MSG_AUDIENCE: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(cancel, pattern=r"^admin_audience:cancel$"),
                CallbackQueryHandler(admin_audience_callback, pattern=r"^admin_audience:"),
            ],
            ADMIN_MSG_IDS: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(filters.TEXT & ~filters.COMMAND, admin_receive_ids),
            ],
            ADMIN_MSG_TEXT: [
                _wiz_cancel,
                _wiz_back,
                MessageHandler(filters.TEXT & ~filters.COMMAND, admin_receive_text),
            ],
            ADMIN_MSG_SCHEDULE: [
                _wiz_cancel,
                _wiz_back,
                CallbackQueryHandler(admin_schedule_callback, pattern=r"^sched:"),
            ],
            STREAM_SCHEDULE_MODE: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                CallbackQueryHandler(
                    stream_schedule_mode_callback, pattern=r"^stream_sched:mode:"
                ),
                CallbackQueryHandler(
                    stream_schedule_vacation_manage_callback,
                    pattern=r"^stream_sched:vac_manage:",
                ),
                CallbackQueryHandler(
                    stream_schedule_tz_callback, pattern=r"^stream_sched:tz:"
                ),
            ],
            STREAM_SCHEDULE_VACATION: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                CallbackQueryHandler(
                    stream_schedule_vacation_callback, pattern=r"^vac:"
                ),
            ],
            STREAM_SCHEDULE_VACATION_AUTO: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                CallbackQueryHandler(
                    stream_schedule_vacation_auto_callback,
                    pattern=r"^stream_sched:vac_auto:[01]$",
                ),
            ],
            STREAM_SCHEDULE_FIX_DAY: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                CallbackQueryHandler(
                    stream_schedule_fix_day_callback,
                    pattern=r"^stream_sched:fix_day:\d+$",
                ),
            ],
            STREAM_SCHEDULE_FIX_SLOTS: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                CallbackQueryHandler(
                    stream_schedule_noop_callback, pattern=r"^stream_sched:noop$"
                ),
                CallbackQueryHandler(
                    stream_schedule_fix_add_callback, pattern=r"^stream_sched:add$"
                ),
                CallbackQueryHandler(
                    stream_schedule_fix_edit_callback,
                    pattern=r"^stream_sched:edit:\d+$",
                ),
                CallbackQueryHandler(
                    stream_schedule_fix_delete_callback,
                    pattern=r"^stream_sched:delete:\d+$",
                ),
                CallbackQueryHandler(
                    stream_schedule_fix_slots_done_callback,
                    pattern=r"^stream_sched:slots_done$",
                ),
            ],
            STREAM_SCHEDULE_FIX_GAME: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, stream_schedule_fix_game),
            ],
            STREAM_SCHEDULE_CONFIRM: [
                _wiz_cancel,
                CallbackQueryHandler(
                    stream_schedule_confirm_callback, pattern=r"^stream_sched:confirm:"
                ),
                CallbackQueryHandler(
                    stream_schedule_tz_callback, pattern=r"^stream_sched:tz:"
                ),
            ],
            STREAM_SCHEDULE_GAME: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^stream_sched:cancel$"),
                CallbackQueryHandler(stream_schedule_skip_callback, pattern=r"^stream_sched:skip$"),
                CallbackQueryHandler(stream_schedule_finish_callback, pattern=r"^stream_sched:finish$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, stream_schedule_game),
            ],
            STREAM_SCHEDULE_PUBLISH: [
                _wiz_cancel,
                CallbackQueryHandler(
                    stream_schedule_publish_callback, pattern=r"^stream_sched:publish:"
                ),
            ],
            STREAM_SCHEDULE_TZ: [
                _wiz_cancel,
                MessageHandler(filters.TEXT & ~filters.COMMAND, stream_schedule_tz),
            ],
            STREAM_SCHEDULE_DURATION: [
                _wiz_cancel,
                CallbackQueryHandler(
                    stream_schedule_duration_callback,
                    pattern=r"^stream_sched:duration:",
                ),
            ],
            SYNC_DAYS: [
                _wiz_cancel,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_sync_days),
            ],
            WATCH_PICK: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(
                    receive_watch_mode_callback, pattern=r"^watch_mode:"
                ),
            ],
            WATCH_CATEGORIES: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(
                    receive_watch_category_callback, pattern=r"^watch_cat:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_watch_category_text),
            ],
            WATCH_DUP: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(
                    receive_watch_dup_callback,
                    pattern=r"^alert_dup:(edit:\d+|continue)$",
                ),
            ],
            WATCH_FILTERS: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(receive_watch_nav_back, pattern=r"^watch_nav:back$"),
                CallbackQueryHandler(
                    receive_watch_filters_callback, pattern=r"^watch_filt:"
                ),
            ],
            WATCH_TAGS: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(receive_watch_nav_back, pattern=r"^watch_nav:back$"),
                CallbackQueryHandler(
                    receive_watch_tags_callback, pattern=r"^watch_tags:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_watch_tags_text),
            ],
            WATCH_VIEWERS: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(receive_watch_nav_back, pattern=r"^watch_nav:back$"),
                CallbackQueryHandler(
                    receive_watch_viewers_callback, pattern=r"^watch_viewers:"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_watch_viewers_text
                ),
            ],
            WATCH_LANGUAGE: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(receive_watch_nav_back, pattern=r"^watch_nav:back$"),
                CallbackQueryHandler(
                    receive_watch_language_callback, pattern=r"^watch_lang:"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_watch_language_text
                ),
            ],
            WATCH_DELIVERY: [
                _wiz_cancel,
                CallbackQueryHandler(cancel, pattern=r"^watch_nav:cancel$"),
                CallbackQueryHandler(receive_watch_nav_back, pattern=r"^watch_nav:back$"),
                CallbackQueryHandler(
                    receive_watch_delivery_callback, pattern=r"^watch_delivery:"
                ),
            ],
            PAUSE_ALERTS_DAYS: [
                MessageHandler(
                    _btn_filter("wizard_cancel"), cancel_pause_notifications
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_pause_notifications_days
                ),
            ],
            RELEASE_SEARCH: [
                _wiz_cancel,
                CallbackQueryHandler(cancel_release_callback, pattern=r"^rel:cancel$"),
                CallbackQueryHandler(
                    start_steam_import_release, pattern=r"^rel:steam$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_release_game_text
                ),
            ],
            STEAM_LIB_ID: [
                _wiz_cancel,
                CallbackQueryHandler(cancel_steam_import, pattern=r"^steam:cancel$"),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_steam_id_text
                ),
            ],
            STEAM_LIB_MODE: [
                _wiz_cancel,
                CallbackQueryHandler(cancel_steam_import, pattern=r"^steam:cancel$"),
                CallbackQueryHandler(
                    on_steam_import_mode, pattern=r"^steam:mode:(once|sync)$"
                ),
            ],
            STEAM_LIB_SYNC_DAYS: [
                _wiz_cancel,
                CallbackQueryHandler(cancel_steam_import, pattern=r"^steam:cancel$"),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_steam_sync_days
                ),
            ],
            RELEASE_PICK: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_release_pick,
                    pattern=r"^rel:(pick:\d+|page:\d+|page:noop|cancel)$",
                ),
            ],
            RELEASE_DUP: [
                _wiz_cancel,
                CallbackQueryHandler(cancel_release_callback, pattern=r"^rel:cancel$"),
                CallbackQueryHandler(
                    receive_release_dup_callback,
                    pattern=r"^alert_dup:(edit:\d+|continue)$",
                ),
            ],
            RELEASE_DATES: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_release_dates_callback,
                    pattern=r"^rel:(toggle:\d+|create|cancel)$",
                ),
            ],
            RELEASE_DAYS: [
                _wiz_cancel,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_release_days),
            ],
            GIVEAWAY_WATCH_SEARCH: [
                _wiz_cancel,
                CallbackQueryHandler(
                    cancel_giveaway_watch_callback, pattern=r"^gvw:cancel$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_giveaway_watch_game_text
                ),
            ],
            GIVEAWAY_WATCH_PICK: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_giveaway_watch_pick,
                    pattern=r"^gvw:(pick:\d+|page:\d+|page:noop|cancel)$",
                ),
            ],
            GIVEAWAY_WATCH_DUP: [
                _wiz_cancel,
                CallbackQueryHandler(
                    cancel_giveaway_watch_callback, pattern=r"^gvw:cancel$"
                ),
                CallbackQueryHandler(
                    receive_giveaway_watch_dup,
                    pattern=r"^alert_dup:(edit:\d+|continue)$",
                ),
            ],
            GIVEAWAY_WATCH_PLATFORMS: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_giveaway_watch_platforms,
                    pattern=r"^gvw:(toggle:\d+|create|create:any|cancel)$",
                ),
            ],
            GIVEAWAY_WATCH_DISCOUNT: [
                _wiz_cancel,
                CallbackQueryHandler(
                    cancel_giveaway_watch_callback, pattern=r"^gvw:cancel$"
                ),
                CallbackQueryHandler(
                    on_giveaway_watch_discount_clear,
                    pattern=r"^gvw:discount:clear$",
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_giveaway_watch_discount
                ),
            ],
            GAME_INFO_SEARCH: [
                _wiz_cancel,
                CallbackQueryHandler(
                    cancel_game_info_callback, pattern=r"^ginfo:cancel$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_game_info_text
                ),
            ],
            GAME_INFO_PICK: [
                _wiz_cancel,
                CallbackQueryHandler(
                    receive_game_info_pick,
                    pattern=r"^ginfo:(pick:\d+|page:\d+|page:noop|cancel)$",
                ),
            ],
            VOD_PROXY_LINK: [
                _wiz_cancel,
                CallbackQueryHandler(
                    cancel_vod_proxy_callback, pattern=r"^vod_proxy:cancel$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_vod_proxy_link
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", dm_only_conv_entry(cancel)),
            CommandHandler("help", dm_only_conv_entry(help_command)),
            MessageHandler(_btn_filter("wizard_cancel"), cancel),
            _wiz_cancel_cb,
            _wiz_back_cb,
        ],
        allow_reentry=True,
        name="main_conversation",
        persistent=True,
    )
    wrap_setup_conversation(
        conv,
        states=(
            ALERT_TYPE,
            AI_SUB_PROMPT,
            AI_SUB_CONFIRM,
            PREMIUM_GATE,
            CHANNEL,
            CHANNEL_DUP,
            DRAFT_RESUME,
            TEMPLATE,
            MANUAL_TEMPLATE_CONFIRM,
            TEMPLATE_TYPO_CONFIRM,
            TEMPLATE_LINK,
            IMAGE_ASK,
            IMAGE_UPLOAD,
            IMAGE_POSITION,
            ADVANCED_OPTIONS,
            TOP_DONATIONS_TEMPLATE,
            COLLAB_TEMPLATE,
            COLLAB_NOTIFY_MODE,
            CUSTOM_BUTTONS,
            MULTISTREAM,
            CATEGORY_FILTER,
            IGNORE_KEYWORDS,
            LINK_PREVIEW,
            DELAY_SEND,
            DELAY_MINUTES,
            REPEAT_ALLOW,
            REPEAT_MUTE_MINUTES,
            REPEATS_MINUTES,
            OVERLAP_OPTIONS,
            SCHEDULE_REMINDER_ASK,
            SCHEDULE_REMINDER_MINUTES,
            SCHEDULE_CANCEL_TEMPLATE,
            EDIT_TEMPLATE,
            EDIT_IGNORE_KEYWORDS,
            EDIT_CATEGORY_FILTER,
            EDIT_DELAY,
            EDIT_REPEAT,
            EDIT_REPEATS,
            EDIT_OVERLAP,
            EDIT_SCHEDULE_REMINDER,
            EDIT_SCHEDULE_CANCEL,
            EDIT_DELETE_AGE,
            EDIT_PIN_UNPIN,
            EDIT_COLLAB,
            EDIT_COLLAB_NOTIFY,
            EDIT_CUSTOM_BUTTONS,
            EDIT_MULTISTREAM,
            CHAT_BUTTON_ASK,
            DEST_TYPE,
            DEST_STREAMER_TOPIC,
            DEST_STREAMER_TOPIC_ICON,
            DEST_CHAT,
            DELETE_OLD,
            DELETE_FAIL_NOTIFY,
            DELETE_AGE_MINUTES,
            PIN_UNPIN_MINUTES,
            SCHEDULE_LIVE_ASK,
            WATCH_PICK,
            WATCH_CATEGORIES,
            WATCH_DUP,
            WATCH_FILTERS,
            WATCH_TAGS,
            WATCH_VIEWERS,
            WATCH_LANGUAGE,
            WATCH_DELIVERY,
            RELEASE_SEARCH,
            RELEASE_PICK,
            RELEASE_DUP,
            RELEASE_DATES,
            RELEASE_DAYS,
            GIVEAWAY_WATCH_SEARCH,
            GIVEAWAY_WATCH_PICK,
            GIVEAWAY_WATCH_DUP,
            GIVEAWAY_WATCH_PLATFORMS,
            GIVEAWAY_WATCH_DISCOUNT,
        ),
    )

    app.add_handler(conv, group=1)
    app.bot_data["main_conv"] = conv

    fm_search_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(
                start_follow_monitor_search, pattern=r"^follow_monitor:search$"
            ),
        ],
        states={
            FM_SEARCH: [
                MessageHandler(
                    _btn_filter("wizard_cancel"), cancel_follow_monitor_search
                ),
                CallbackQueryHandler(
                    cancel_follow_monitor_search, pattern=r"^wizard_nav:cancel$"
                ),
                CommandHandler("cancel", cancel_follow_monitor_search),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_follow_monitor_search
                ),
            ],
        },
        fallbacks=[
            MessageHandler(_btn_filter("wizard_cancel"), cancel_follow_monitor_search),
            CallbackQueryHandler(
                cancel_follow_monitor_search, pattern=r"^wizard_nav:cancel$"
            ),
            CommandHandler("cancel", cancel_follow_monitor_search),
            MessageHandler(_btn_filter("follow_monitor"), cancel_follow_monitor_search),
            MessageHandler(_btn_filter("other"), cancel_follow_monitor_search),
            MessageHandler(_btn_filter("back"), cancel_follow_monitor_search),
        ],
        allow_reentry=True,
        name="follow_monitor_search",
        persistent=True,
    )
    app.add_handler(fm_search_conv, group=1)

    giveaways_discount_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(
                start_giveaways_discount, pattern=r"^gv:discount$"
            ),
        ],
        states={
            GIVEAWAYS_DISCOUNT: [
                MessageHandler(
                    _btn_filter("wizard_cancel"), cancel_giveaways_discount
                ),
                CommandHandler("cancel", cancel_giveaways_discount),
                CallbackQueryHandler(
                    on_giveaways_discount_clear, pattern=r"^gv:discount:clear$"
                ),
                CallbackQueryHandler(
                    cancel_giveaways_discount, pattern=r"^gv:hub$"
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, receive_giveaways_discount
                ),
            ],
        },
        fallbacks=[
            MessageHandler(_btn_filter("wizard_cancel"), cancel_giveaways_discount),
            CallbackQueryHandler(
                cancel_giveaways_discount, pattern=r"^wizard_nav:cancel$"
            ),
            CommandHandler("cancel", cancel_giveaways_discount),
            CallbackQueryHandler(
                cancel_giveaways_discount, pattern=r"^gv:hub$"
            ),
        ],
        allow_reentry=True,
        name="giveaways_discount",
        persistent=True,
    )
    app.add_handler(giveaways_discount_conv, group=1)

    def _clear_stuck_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        for c in (conv, fm_search_conv, giveaways_discount_conv):
            try:
                key = c._get_key(update)
            except Exception:
                continue
            if key in c._conversations:
                del c._conversations[key]
                context.user_data.clear()

    async def wake_stuck_on_menu_callback(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        # Inline menu buttons (edit/list/etc.) must break a stuck wizard conversation.
        _clear_stuck_conversation(update, context)

    async def wake_stuck_on_menu_message(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        # Reply main-menu taps during create/edit must NOT wipe wizard user_data —
        # that left ConversationHandler able to finish with an empty payload
        # (save_failed) while an autosaved draft sometimes remained.
        # Exception: ➕ New is an allow_reentry restart of the same wizard.
        from handlers.wizard import reject_menu_during_subscription_setup

        text = (
            (update.effective_message.text or "").strip()
            if update.effective_message
            else ""
        )
        if text not in all_btn_texts("new"):
            if await reject_menu_during_subscription_setup(
                update, context
            ):
                raise ApplicationHandlerStop
        _clear_stuck_conversation(update, context)

    async def orphan_wizard_nav(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # After deploy, wizard ReplyKeyboard/inline nav may remain while conversation is gone.
        from handlers.premium_gift import _GIFT_WIZ_TOKEN, gift_wiz_cancel

        if context.user_data.get(_GIFT_WIZ_TOKEN):
            await gift_wiz_cancel(update, context)
            return
        for c in (conv, fm_search_conv, giveaways_discount_conv):
            try:
                key = c._get_key(update)
            except Exception:
                continue
            if key is not None and key in c._conversations:
                return
        user_id = update.effective_user.id
        lang = _user_lang(context, user_id)
        await retire_setup_ui(context.bot, context)
        context.user_data.clear()
        if update.callback_query:
            await update.callback_query.answer()
            try:
                await retire_setup_card(context.bot, update.callback_query, context)
            except BadRequest:
                pass
            await context.bot.send_message(
                reply_chat_id(update),
                t("cancelled", lang),
                reply_markup=_menu(lang, user_id),
            )
            return
        await update.effective_message.reply_text(
            t("cancelled", lang),
            reply_markup=_menu(lang, user_id),
        )

    # group=-1 runs before menu/conversation handlers and clears a stuck wizard.
    app.add_handler(
        CallbackQueryHandler(
            wake_stuck_on_menu_callback,
            pattern=(
                r"^(edit:\d+$|edit_f:|edit_sec:|edit_set:|edit_type_pick:|edit_type_pick_cancel:|toggle:|alert_pause:\d+$|imp_en:|enable_all$|delete:\d+$|"
                r"wzfinish:\d+$|wztopic:\d+$|wzsilent:\d+$|"
                r"welcome_en:\d+$|welcome_del:\d+$|welcome_offer:(yes|no|new)$|"
                r"delivery_fail_del:|"
                r"delete_sel:|delete_go$|delete_all$|delete_all:(yes|no)$|delete_clear$|delete_type:|"
                r"delete_cart_open$|delete_cart_type:|delete_cart_sel:|delete_cart_restore_go$|delete_cart_clear$|"
                r"list_type:|list_del:\d+$|list_del_ok:\d+$|list_del_no:\d+$|"
                r"sb_edit:\d+$|sb_edit_f:|sb_delete:|"
                r"sys_updates:|sys_availability:|sys_other:|sys_promo:|sys_sync:|sys_beta:|"
                r"whisper_alerts:|"
                r"follow_monitor:|"
                r"import_mode:|sync:|premium:|premium_early:|ref_wd:|watch:|alert_history:)"
            ),
        ),
        group=-1,
    )
    app.add_handler(
        MessageHandler(
            (
                _btn_filter("feedback")
                | _btn_filter("manage")
                | _btn_filter("import_twitch")
                | _btn_filter("list")
                | _btn_filter("cart")
                | _btn_filter("edit")
                | _btn_filter("delete")
                | _btn_filter("pause_notifications")
                | _btn_filter("alert_history")
                | _btn_filter("other")
                | _btn_filter("settings")
                | _btn_filter("bot_settings")
                | _btn_filter("premium")
                | _btn_filter("auth_tokens")
                | _btn_filter("auth_tokens_revoke_twitch")
                | _btn_filter("auth_tokens_revoke_donationalerts")
                | _btn_filter("topics_support")
                | _btn_filter("team_work")
                | _btn_filter("partner")
                | _btn_filter("partner_stats")
                | _btn_filter("partner_link")
                | _btn_filter("partner_withdraw")
                | _btn_filter("partner_withdrawals")
                | _btn_filter("back_settings")
                | _btn_filter("back_bot_settings")
                | _btn_filter("admin_withdrawals")
                | _btn_filter("new")
                | _btn_filter("watch")
                | _btn_filter("game_info")
                | _btn_filter("channel_stats")
                | _btn_filter("audio_watch")
                | _btn_filter("chat")
                | _btn_filter("create_schedule")
                | _btn_filter("back")
                | _btn_filter("language")
                | _btn_filter("sys_notifications")
                | _btn_filter("ignored_words")
                | _btn_filter("whisper_alerts")
                | _btn_filter("follow_monitor")
                | _btn_filter("sync_subs")
                | _btn_filter("admin")
                | _btn_filter("broadcast")
                | _btn_filter("scheduled_broadcasts")
                | _btn_filter("sent_broadcasts")
                | _btn_filter("stats")
                | _btn_filter("reload_locales")
            ),
            wake_stuck_on_menu_message,
        ),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(
            admin_cancel_subscription_lookup, pattern=r"^admin_sub:cancel$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            admin_pick_subscription_lookup, pattern=r"^admin_sub:pick:\d+$"
        ),
        group=0,
    )
    app.add_handler(
        CallbackQueryHandler(
            admin_more_subscription_lookup, pattern=r"^admin_sub:more:\d+:\d+$"
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND,
            handle_admin_subscription_lookup,
        ),
        group=-1,
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND,
            handle_chat_team_lookup,
        ),
        group=-1,
    )
    app.add_handler(MessageHandler(_btn_filter("wizard_cancel"), orphan_wizard_nav), group=0)
    app.add_handler(MessageHandler(_btn_filter("wizard_back"), orphan_wizard_nav), group=0)
    app.add_handler(
        CallbackQueryHandler(orphan_wizard_nav, pattern=r"^wizard_nav:(cancel|back)$"),
        group=0,
    )
    # After deploy/restart: schedule wizard inline (slots / vacation) with no conversation.
    app.add_handler(
        CallbackQueryHandler(
            orphan_stream_schedule_callback,
            pattern=r"^(stream_sched:|vac:)",
        ),
        group=0,
    )
    # Gift customize wizard (outside ConversationHandler).
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            _gift_wiz_text_router,
            block=False,
        ),
        group=1,
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.PHOTO,
            _gift_wiz_photo_router,
            block=False,
        ),
        group=1,
    )
    # After all menu ReplyKeyboard handlers — must not steal Settings/etc.
    # Private only: group/forum text must not hijack an open scheduled-edit session.
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            receive_sb_edit_text,
            block=False,
        ),
        group=0,
    )
    # After ConversationHandler: Twitch URL outside create/edit → offer wizard.
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            offer_twitch_link_wizard,
        ),
        group=2,
    )

    from config import CHECK_INTERVAL, STREAM_PREVIEW_REFRESH_SECONDS
    from handlers.background_jobs import (
        JOB_CHECK_STREAMS,
        JOB_STREAM_PREVIEWS,
        JOB_RGG_LIVE_UPDATES,
        install_scheduler_visibility,
        leader_job as _leader_job,
        run_job_with_budget,
        schedule_giveaways_digest_startup,
        sync_optional_jobs,
    )
    from handlers.drops import (
        on_drops_digest_off,
        on_drops_digest_toggle,
        on_drops_get_alerts,
    )
    from handlers.stream_preview import check_stream_previews
    from handlers.rgg_live_update import check_rgg_live_updates

    app.add_handler(
        CallbackQueryHandler(on_drops_digest_toggle, pattern=r"^drops_digest:toggle$")
    )
    app.add_handler(
        CallbackQueryHandler(on_drops_digest_off, pattern=r"^drops_digest:off$")
    )
    app.add_handler(
        CallbackQueryHandler(on_drops_get_alerts, pattern=r"^drops_get:")
    )
    app.add_handler(
        CallbackQueryHandler(
            on_giveaways_callback,
            pattern=r"^gv:(?!watch$|steam$|discount(?:$|:))",
        )
    )

    install_scheduler_visibility(app.job_queue)
    # coalesce + named jobs: skipped overlapping ticks are visible via listener,
    # and preview captures (~30s+) must not run inside the 60s stream poll.
    def _stream_job_kwargs(job_id: str, *, misfire_grace: int | None = None) -> dict:
        return {
            "id": job_id,
            "replace_existing": True,
            "max_instances": 1,
            "coalesce": True,
            "misfire_grace_time": max(
                30, int(misfire_grace if misfire_grace is not None else CHECK_INTERVAL)
            ),
        }

    app.job_queue.run_repeating(
        run_job_with_budget(JOB_CHECK_STREAMS, CHECK_INTERVAL, check_streams),
        interval=CHECK_INTERVAL,
        first=10,
        name=JOB_CHECK_STREAMS,
        job_kwargs=_stream_job_kwargs(JOB_CHECK_STREAMS),
    )
    app.job_queue.run_repeating(
        _leader_job(probe_telegram_circuit),
        interval=30,
        first=20,
        name="probe_telegram_circuit",
        job_kwargs={
            "id": "probe_telegram_circuit",
            "replace_existing": True,
            "misfire_grace_time": 60,
            "coalesce": True,
        },
    )
    # Preview media refreshes every ~30 min; poll every few minutes, not every live tick.
    # Video MP4/GIF capture often exceeds 60s (and can outlive _preview_poll); do not
    # wrap with run_job_with_budget — cutting mid-capture leaves half-updated alerts.
    # Grace must cover a long capture so deploys don't misfire.
    _preview_poll = max(
        int(CHECK_INTERVAL),
        min(300, max(60, int(STREAM_PREVIEW_REFRESH_SECONDS) // 6)),
    )
    app.job_queue.run_repeating(
        _leader_job(check_stream_previews),
        interval=_preview_poll,
        first=25,
        name=JOB_STREAM_PREVIEWS,
        job_kwargs=_stream_job_kwargs(JOB_STREAM_PREVIEWS, misfire_grace=180),
    )
    # RGG Land {rgg_*} live-edit: rare poll while stream online (HTML scrape, cached).
    _rgg_poll = max(int(CHECK_INTERVAL), 180)
    app.job_queue.run_repeating(
        run_job_with_budget(
            JOB_RGG_LIVE_UPDATES, _rgg_poll, check_rgg_live_updates
        ),
        interval=_rgg_poll,
        first=40,
        name=JOB_RGG_LIVE_UPDATES,
        job_kwargs=_stream_job_kwargs(JOB_RGG_LIVE_UPDATES, misfire_grace=_rgg_poll),
    )
    # IGDB release unix dates are midnight UTC; tick at that boundary.
    # Startup run_once catches overdue alerts after deploy/restart.
    app.job_queue.run_daily(
        _leader_job(check_release_watch_alerts),
        time=time(0, 0, tzinfo=timezone.utc),
        name="check_release_watch_alerts",
        job_kwargs=_stream_job_kwargs(
            "check_release_watch_alerts", misfire_grace=24 * 3600
        ),
    )
    # Free-user KnockAds: fill-in DM if no live-alert ad was sent today.
    app.job_queue.run_daily(
        _leader_job(run_daily_knockads),
        time=time(15, 0, tzinfo=timezone.utc),
        name="knockads_daily",
        job_kwargs=_stream_job_kwargs("knockads_daily", misfire_grace=6 * 3600),
    )
    app.job_queue.run_once(
        _leader_job(check_release_watch_alerts),
        when=120,
        name="check_release_watch_alerts_startup",
        job_kwargs={
            "id": "check_release_watch_alerts_startup",
            "replace_existing": True,
            "max_instances": 1,
            "misfire_grace_time": 600,
        },
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "announce_new_beta_features",
            3600,
            announce_new_beta_features,
        ),
        interval=3600,
        first=90,
        name="announce_new_beta_features",
        job_kwargs=_stream_job_kwargs(
            "announce_new_beta_features", misfire_grace=3600
        ),
    )
    sync_optional_jobs(app.job_queue, db)
    try:
        restore_follow_live_eventsubs(db, twitch)
    except Exception:
        logger.exception("follow_monitor live EventSub restore failed")
    schedule_giveaways_digest_startup(app.job_queue, db)
    app.job_queue.run_repeating(
        run_job_with_budget(
            "process_scheduled_broadcasts",
            60,
            process_scheduled_broadcasts,
        ),
        interval=60,
        first=20,
        name="process_scheduled_broadcasts",
        job_kwargs=_stream_job_kwargs("process_scheduled_broadcasts", misfire_grace=60),
    )
    app.job_queue.run_repeating(
        run_job_with_budget("purge_old_broadcasts", 24 * 3600, purge_old_broadcasts),
        interval=24 * 3600,
        first=300,
        name="purge_old_broadcasts",
        job_kwargs=_stream_job_kwargs(
            "purge_old_broadcasts", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "purge_expired_clip_compilations",
            3600,
            purge_expired_clip_compilations,
        ),
        interval=3600,
        first=240,
        name="purge_expired_clip_compilations",
        job_kwargs=_stream_job_kwargs(
            "purge_expired_clip_compilations", misfire_grace=3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "purge_stale_previous_messages",
            3600,
            purge_stale_previous_messages,
        ),
        interval=3600,
        first=210,
        name="purge_stale_previous_messages",
        job_kwargs=_stream_job_kwargs(
            "purge_stale_previous_messages", misfire_grace=3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "unpin_due_alert_pins",
            300,
            unpin_due_alert_pins,
        ),
        interval=300,
        first=270,
        name="unpin_due_alert_pins",
        job_kwargs=_stream_job_kwargs(
            "unpin_due_alert_pins", misfire_grace=600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "purge_due_dm_topic_user_messages",
            3600,
            purge_due_dm_topic_user_messages,
        ),
        interval=3600,
        first=225,
        name="purge_due_dm_topic_user_messages",
        job_kwargs=_stream_job_kwargs(
            "purge_due_dm_topic_user_messages", misfire_grace=3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget("offer_due_welcome_demos", 900, offer_due_welcome_demos),
        interval=900,
        first=120,
        name="offer_due_welcome_demos",
        job_kwargs=_stream_job_kwargs("offer_due_welcome_demos", misfire_grace=900),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "offer_due_wizard_draft_reminds", 900, offer_due_wizard_draft_reminds
        ),
        interval=900,
        first=150,
        name="offer_due_wizard_draft_reminds",
        job_kwargs=_stream_job_kwargs(
            "offer_due_wizard_draft_reminds", misfire_grace=900
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "purge_expired_blocked_users",
            24 * 3600,
            purge_expired_blocked_users,
        ),
        interval=24 * 3600,
        first=400,
        name="purge_expired_blocked_users",
        job_kwargs=_stream_job_kwargs(
            "purge_expired_blocked_users", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget("purge_inactive_users", 24 * 3600, purge_inactive_users),
        interval=24 * 3600,
        first=420,
        name="purge_inactive_users",
        job_kwargs=_stream_job_kwargs(
            "purge_inactive_users", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "purge_stale_log_tables",
            24 * 3600,
            purge_stale_log_tables,
        ),
        interval=24 * 3600,
        first=450,
        name="purge_stale_log_tables",
        job_kwargs=_stream_job_kwargs(
            "purge_stale_log_tables", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "refresh_broadcast_feedback_keyboards",
            3600,
            refresh_broadcast_feedback_keyboards,
        ),
        interval=3600,
        first=15,
        name="refresh_broadcast_feedback_keyboards",
        job_kwargs=_stream_job_kwargs(
            "refresh_broadcast_feedback_keyboards", misfire_grace=3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget("check_twitch_status", 120, check_twitch_status),
        interval=120,
        first=40,
        name="check_twitch_status",
        job_kwargs=_stream_job_kwargs("check_twitch_status", misfire_grace=120),
    )
    app.job_queue.run_repeating(
        run_job_with_budget("check_cursor_status", 120, check_cursor_status),
        interval=120,
        first=55,
        name="check_cursor_status",
        job_kwargs=_stream_job_kwargs("check_cursor_status", misfire_grace=120),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "poll_posthog_inbox_reports",
            300,
            poll_posthog_inbox_reports,
        ),
        interval=300,
        first=60,
        name="poll_posthog_inbox_reports",
        job_kwargs=_stream_job_kwargs("poll_posthog_inbox_reports", misfire_grace=300),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "weekly_new_users_report",
            7 * 24 * 3600,
            weekly_new_users_report,
        ),
        interval=7 * 24 * 3600,
        first=_seconds_until_next_weekly_report(),
        name="weekly_new_users_report",
        job_kwargs=_stream_job_kwargs(
            "weekly_new_users_report", misfire_grace=7 * 24 * 3600
        ),
    )
    app.job_queue.run_monthly(
        _leader_job(monthly_new_users_report),
        when=time(10, 0, tzinfo=SCHEDULE_TZ),
        day=1,
        name="monthly_new_users_report",
        job_kwargs=_stream_job_kwargs(
            "monthly_new_users_report", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_monthly(
        _leader_job(monthly_lucky_premium),
        when=time(10, 15, tzinfo=SCHEDULE_TZ),
        day=1,
        name="monthly_lucky_premium",
        job_kwargs=_stream_job_kwargs(
            "monthly_lucky_premium", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget("ai_clips_auto", 20 * 60, poll_ai_clips_auto),
        interval=20 * 60,
        first=180,
        name="ai_clips_auto",
        job_kwargs=_stream_job_kwargs("ai_clips_auto", misfire_grace=20 * 60),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "daily_bot_stats_snapshot",
            24 * 3600,
            daily_bot_stats_snapshot,
        ),
        interval=24 * 3600,
        first=_seconds_until_next_daily_stats(),
        name="daily_bot_stats_snapshot",
        job_kwargs=_stream_job_kwargs(
            "daily_bot_stats_snapshot", misfire_grace=24 * 3600
        ),
    )
    app.job_queue.run_repeating(
        run_job_with_budget(
            "daily_premium_purchases_report",
            24 * 3600,
            daily_premium_purchases_report,
        ),
        interval=24 * 3600,
        first=_seconds_until_next_premium_digest(),
        name="daily_premium_purchases_report",
        job_kwargs=_stream_job_kwargs(
            "daily_premium_purchases_report", misfire_grace=24 * 3600
        ),
    )
    request_context.instrument(app)
    return app
