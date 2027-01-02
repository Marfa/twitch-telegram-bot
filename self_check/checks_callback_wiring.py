"""Level C: inline callback_data and menu Reply buttons wired in bot.py."""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from handlers.drops import _digest_alert_keyboard
from i18n import (
    admin_menu_inline,
    admin_other_audience_keyboard,
    admin_type_keyboard,
    alert_type_keyboard,
    auth_tokens_menu_inline,
    bot_settings_menu_inline,
    broadcast_menu_inline,
    new_sub_other_keyboard,
    other_menu_inline,
    partner_menu_inline,
    settings_menu_inline,
    advanced_options_keyboard,
    channel_dup_keyboard,
    image_position_keyboard,
    collab_notify_mode_keyboard,
    custom_buttons_keyboard,
    delay_keyboard,
    delete_old_keyboard,
    dest_bind_keyboard,
    dest_keyboard,
    dest_streamer_topic_delete_keyboard,
    dest_streamer_topic_icon_keyboard,
    dest_streamer_topic_keyboard,
    topics_support_delete_keyboard,
    drops_catalog_keyboard,
    edit_bool_keyboard,
    edit_game_options_keyboard,
    edit_options_keyboard,
    ignored_words_keyboard,
    ignore_igdb_delete_keyboard,
    ignore_igdb_pick_keyboard,
    ignore_keywords_keyboard,
    import_mode_keyboard,
    language_keyboard,
    link_preview_keyboard,
    premium_actions_keyboard,
    premium_gate_keyboard,
    premium_get_free_keyboard,
    premium_gift_keyboard,
    premium_label_keyboard,
    premium_owned_keyboard,
    premium_refund_confirm_keyboard,
    premium_refund_list_keyboard,
    schedule_calendar_days_keyboard,
    schedule_keyboard,
    schedule_month_keyboard,
    edit_updated_keyboard,
    setup_done_keyboard,
    welcome_start_keyboard,
    stream_schedule_confirm_keyboard,
    stream_schedule_day_keyboard,
    stream_schedule_duration_keyboard,
    stream_schedule_fix_day_keyboard,
    stream_schedule_mode_keyboard,
    stream_schedule_publish_keyboard,
    stream_schedule_vacation_active_keyboard,
    stream_schedule_vacation_auto_keyboard,
    sync_settings_keyboard,
    sys_notifications_keyboard,
    manual_template_confirm_keyboard,
    template_strip_keyboard,
    watch_cats_nav_keyboard,
    whisper_alerts_keyboard,
    follow_monitor_keyboard,
)
from telegram import InlineKeyboardMarkup

_ROOT = Path(__file__).resolve().parents[1]
_SAMPLE_SUB = 42
_SAMPLE_WD = 7

# Same keys as i18n.all_menu_buttons() source tuple.
_MENU_BTN_KEYS = (
    "new",
    "import_twitch",
    "manage",
    "list",
    "edit",
    "delete",
    "cart",
    "pause_notifications",
    "feedback",
    "create_schedule",
    "alert_history",
    "other",
    "settings",
    "language",
    "admin",
    "demo",
    "broadcast",
    "broadcast_new",
    "scheduled_broadcasts",
    "sent_broadcasts",
    "stats",
    "reload_locales",
    "back",
    "sys_notifications",
    "ignored_words",
    "whisper_alerts",
    "follow_monitor",
    "ai_clips",
    "beta_mode",
    "sync_subs",
    "default_alert_settings",
    "premium",
    "partner",
    "auth_tokens",
    "auth_tokens_revoke_twitch",
    "auth_tokens_revoke_donationalerts",
    "topics_support",
    "team_work",
    "partner_stats",
    "partner_link",
    "partner_withdraw",
    "partner_withdrawals",
    "back_settings",
    "admin_withdrawals",
    "watch",
)

_WIZARD_BTN_KEYS = ("wizard_back", "wizard_cancel")

# Hand-picked samples for dynamic callback_data templates.
_EXTRA_CALLBACKS: tuple[tuple[str, str], ...] = (
    ("ai_sub_confirm", "ai_sub:confirm"),
    ("ai_sub_retry", "ai_sub:retry"),
    ("ai_sub_cancel", "ai_sub:cancel"),
    ("admin_sub_pick", "admin_sub:pick:123456"),
    ("admin_sub_more", "admin_sub:more:123456:5"),
    ("admin_sub_cancel", "admin_sub:cancel"),
    ("chat_team_chat", "chat_team:chat:-100123"),
    ("chat_team_del", "chat_team:del:-100123:42"),
    ("chat_team_pick", "chat_team:pick:42"),
    ("chat_team_new", "chat_team:new"),
    ("chat_team_chats", "chat_team:chats"),
    ("menu_bot_settings_team", "menu_bot_settings:team"),
    ("edit_pick", f"edit:{_SAMPLE_SUB}"),
    ("edit_type", "edit_type:live"),
    ("list_type", "list_type:live"),
    ("list_steam_sync", "list_steam_sync:toggle"),
    ("list_page", "list_page:1"),
    ("list_page_noop", "list_page:noop"),
    ("edit_page", "edit_page:1"),
    ("edit_page_noop", "edit_page:noop"),
    ("delete_page", "delete_page:1"),
    ("delete_page_noop", "delete_page:noop"),
    ("delete_cart_page", "delete_cart_page:1"),
    ("delete_cart_page_noop", "delete_cart_page:noop"),
    ("share_show", f"share_show:{_SAMPLE_SUB}"),
    ("share_accept", "share_accept:abc123XYZ_-"),
    ("share_dup_edit", f"share_dup:edit:{_SAMPLE_SUB}"),
    ("share_dup_continue", "share_dup:continue:abc123XYZ_-"),
    ("alert_dup_edit", f"alert_dup:edit:{_SAMPLE_SUB}"),
    ("alert_dup_continue", "alert_dup:continue"),
    ("rel_streams", "rel:streams:42"),
    ("ginfo_remind", "ginfo:remind:42"),
    ("rel_del", "rel:del:42"),
    ("gv_hub", "gv:hub"),
    ("gv_stores", "gv:stores"),
    ("gv_platforms", "gv:platforms"),
    ("gv_discount", "gv:discount"),
    ("gv_discount_clear", "gv:discount:clear"),
    ("gv_disable", "gv:disable"),
    ("gv_fresh", "gv:fresh"),
    ("gv_watch", "gv:watch"),
    ("gv_steam", "gv:steam"),
    ("gv_details", "gv:details"),
    ("gv_more", "gv:more:5"),
    ("gv_streams", "gv:streams:42"),
    ("gv_stores_toggle", "gv:stores:toggle:steam"),
    ("share_decline", "share_decline"),
    ("gift_accept", "gift_accept:abc123XYZ_-"),
    ("gift_decline", "gift_decline"),
    ("premium_gift", "premium:gift"),
    ("premium_gift_month", "premium:gift_month"),
    ("premium_gift_skip_msg", "premium:gift_skip_msg"),
    ("twitch_link_start", "twitch_link:start:shroud"),
    ("twitch_link_start_team", "twitch_link:start:team/livecoders"),
    ("twitch_link_decline", "twitch_link:decline"),
    ("list_del", f"list_del:{_SAMPLE_SUB}"),
    ("list_del_ok", f"list_del_ok:{_SAMPLE_SUB}"),
    ("list_del_no", f"list_del_no:{_SAMPLE_SUB}"),
    ("toggle", f"toggle:{_SAMPLE_SUB}"),
    ("alert_pause", f"alert_pause:{_SAMPLE_SUB}"),
    ("enable_all", "enable_all"),
    ("menu_subs_delete", "menu_subs:delete"),
    ("delete_go", "delete_go"),
    ("delete_all", "delete_all"),
    ("delete_all_yes", "delete_all:yes"),
    ("delete_all_no", "delete_all:no"),
    ("delete_sel", f"delete_sel:{_SAMPLE_SUB}"),
    ("ignore_igdb_pick", "ignore_igdb:pick:0"),
    ("ignore_igdb_del_sel", "ignore_igdb_del:sel:0"),
    ("ignored_words_igdb", "ignored_words:igdb"),
    ("watch_again", "watch:again"),
    ("watch_cat", "watch_cat:lucky"),
    ("watch_mode", "watch_mode:alert"),
    ("watch_nav", "watch_nav:cancel"),
    ("alert_history_page", "alert_history:page:1"),
    ("alert_history_more", "alert_history:more"),
    ("alert_history_menu", "alert_history:menu"),
    ("sched_apply", "sched:date:0"),
    ("sched_calendar", "sched:calendar"),
    ("sched_month", "sched:month:2026-09"),
    ("schq_pick", "schq:week:123456"),
    ("schq_list", "schq:list:day"),
    ("sb_sched_calendar", "sb_sched:calendar"),
    ("sb_edit", f"sb_edit:{_SAMPLE_SUB}"),
    ("bcf_up", f"bcf:up:{_SAMPLE_SUB}"),
    ("bcf_down", f"bcf:down:{_SAMPLE_SUB}"),
    ("sent_more", "menu_broadcast:sent_more:5"),
    ("knockads_approve", "ka:ok:12"),
    ("knockads_reject", "ka:no:12"),
    ("dm_menu", "dm_menu"),
    ("setup_test", f"setup_test:{_SAMPLE_SUB}"),
    ("premium_month", "premium:month"),
    ("premium_gate", "premium_gate:skip"),
    ("premium_gate_buy_feat", "premium_gate:buy_feat"),
    ("premium_cancel_reason", "premium:cancel_reason:stars::price"),
    ("premium_cancel_reason_skip", "premium:cancel_reason:stars::skip"),
    ("premium_cancel_reason_other", "premium:cancel_reason:stars::other"),
    ("premium_refund", "premium:refund"),
    ("premium_refund_pick", "premium:refund_pick:42"),
    ("premium_refund_yes", "premium:refund_yes:42"),
    ("premium_refund_no", "premium:refund_no:42"),
    ("premium_trial_offer_dismiss", "premium:trial_offer_dismiss"),
    ("premium_early", "premium_early:continue"),
    ("beta_toggle", "beta:toggle:demo_feat"),
    ("ref_wd", f"ref_wd:paid:{_SAMPLE_WD}"),
    ("welcome_en", f"welcome_en:{_SAMPLE_SUB}"),
    ("welcome_offer_yes", "welcome_offer:yes"),
    ("welcome_offer_no", "welcome_offer:no"),
    ("welcome_offer_new", "welcome_offer:new"),
    ("wizard_draft_remind_go", "wizard_draft_remind:go"),
    ("welcome_start_new", "welcome_start:new"),
    ("welcome_start_help", "welcome_start:help"),
    ("welcome_del", f"welcome_del:{_SAMPLE_SUB}"),
    ("delivery_fail", f"delivery_fail_del:{_SAMPLE_SUB}"),
    ("edit_set", f"edit_set:{_SAMPLE_SUB}:preview:1"),
    ("edit_f", f"edit_f:{_SAMPLE_SUB}:template"),
    ("edit_apply_defaults", f"edit_f:{_SAMPLE_SUB}:apply_defaults"),
    ("edit_defaults_locked", f"edit_f:{_SAMPLE_SUB}:defaults_locked"),
    ("defedit_save", "defedit:0:save"),
    ("defedit_template", "defedit:0:template"),
    ("advopt_apply_defaults", "advopt:toggle:apply_defaults"),
    ("advopt_section_advanced", "advopt:section:advanced"),
    ("advopt_streamer_topic", "advopt:toggle:streamer_topic"),
    ("advopt_collab", "advopt:toggle:collab"),
    ("advopt_silent", "advopt:toggle:silent"),
    ("edit_collab", f"edit_f:{_SAMPLE_SUB}:collab"),
    ("collab_notify_new", "collab_notify:toggle:new"),
    ("collab_notify_edit", "collab_notify:toggle:edit"),
    ("collab_notify_next", "collab_notify:next"),
    ("advopt_locked", "advopt:locked"),
    ("topics_toggle", "topics:toggle"),
    ("topics_intro_toggle", "topics:intro_toggle"),
    ("topics_delete_yes", "topics:delete_yes"),
    ("topics_delete_no", "topics:delete_no"),
    ("topics_intro_delete_yes", "topics:intro_delete_yes"),
    ("topics_intro_delete_no", "topics:intro_delete_no"),
    ("edit_g_tags", f"edit_g:{_SAMPLE_SUB}:tags"),
    ("edit_g_mature", f"edit_g:{_SAMPLE_SUB}:mature"),
    ("edit_r_days", f"edit_r:{_SAMPLE_SUB}:days"),
    ("edit_r_platforms", f"edit_r:{_SAMPLE_SUB}:platforms"),
    ("edit_gw_platforms", f"edit_gw:{_SAMPLE_SUB}:platforms"),
    ("edit_gw_discount", f"edit_gw:{_SAMPLE_SUB}:discount"),
    ("gvw_discount_clear", "gvw:discount:clear"),
    ("rel_pick", "rel:pick:1"),
    ("rel_page", "rel:page:1"),
    ("rel_page_noop", "rel:page:noop"),
    ("rel_toggle", "rel:toggle:0"),
    ("rel_create", "rel:create"),
    ("rel_cancel", "rel:cancel"),
    ("edit_change_type", f"edit_f:{_SAMPLE_SUB}:change_type"),
    ("edit_copy", f"edit_f:{_SAMPLE_SUB}:copy"),
    ("edit_copy_change", f"edit_f:{_SAMPLE_SUB}:copy_change"),
    ("edit_test_alert", f"edit_f:{_SAMPLE_SUB}:test_alert"),
    ("edit_type_pick", f"edit_type_pick:change:{_SAMPLE_SUB}:category"),
    ("edit_type_pick_cancel", f"edit_type_pick_cancel:change:{_SAMPLE_SUB}"),
    ("stream_sched_mode", "stream_sched:mode:week"),
    ("stream_sched_vacation", "stream_sched:mode:vacation"),
    ("stream_sched_skip_today", "stream_sched:mode:skip_today"),
    ("stream_sched_vac_manage", "stream_sched:vac_manage:exit"),
    ("stream_sched_vac_auto", "stream_sched:vac_auto:1"),
    ("vac_month", "vac:month:2026-09"),
    ("vac_date", "vac:date:0"),
    ("stream_sched_duration", "stream_sched:duration:2"),
    ("stream_sched_fix", "stream_sched:fix_day:0"),
    ("lang", "lang:ru"),
    ("lang_cancel", "lang:cancel"),
    ("ai_clips_cancel", "ai_clips:cancel"),
    ("ai_clips_vod", "ai_clips:vod:123456789"),
    ("ai_clips_status", "ai_clips:status"),
    ("ai_clips_auto", "ai_clips:auto"),
    ("ai_clips_compile", "ai_clips:compile"),
    ("ai_clips_compile_period", "ai_clips:compile_period:7d"),
    ("ai_clips_back", "ai_clips:back"),
    ("ai_clips_rerun", "ai_clips:rerun:123456789"),
    ("ai_clips_page", "ai_clips:page:1"),
    ("ai_clips_clips_page", "ai_clips:clips_page:1"),
    ("import_mode", "import_mode:once"),
    ("import_oauth_cancel", "import_oauth:cancel"),
    ("import_oauth_manual", "import_oauth:manual"),
    ("sched_save_token", "sched_save_token:1"),
    ("image_ask_game_cover", "image_ask:game_cover"),
    ("image_ask_ai_image", "image_ask:ai_image"),
    ("image_ask_stream_preview", "image_ask:stream_preview"),
    ("image_ask_stream_video_preview", "image_ask:stream_video_preview"),
    ("image_ask_stream_file_video_preview", "image_ask:stream_file_video_preview"),
    ("image_ask_next", "image_ask:next"),
)


def _bot_source() -> str:
    return (_ROOT / "bot.py").read_text(encoding="utf-8")


def _callback_patterns(src: str) -> list[re.Pattern[str]]:
    raw = re.findall(r"pattern=r\"([^\"]+)\"", src)
    return [re.compile(p) for p in raw]


def _callbacks_from_markup(markup: InlineKeyboardMarkup | None) -> list[str]:
    if markup is None:
        return []
    out: list[str] = []
    for row in markup.inline_keyboard:
        for key in row:
            if key.callback_data:
                out.append(key.callback_data)
    return out


def _keyboard_samples() -> list[tuple[str, InlineKeyboardMarkup]]:
    loc = "ru"
    today = date(2026, 8, 26)
    fix_dates = [today, today + timedelta(days=1)]
    samples: list[tuple[str, Any, dict[str, Any]]] = [
        ("alert_type", alert_type_keyboard, {"lang": loc, "show_drops": True}),
        (
            "alert_type_release",
            alert_type_keyboard,
            {"lang": loc, "show_drops": True, "show_release": True},
        ),
        (
            "alert_type_giveaways",
            alert_type_keyboard,
            {
                "lang": loc,
                "show_drops": True,
                "show_release": True,
                "show_giveaways": True,
            },
        ),
        ("new_sub_other", new_sub_other_keyboard, {"lang": loc}),
        ("other_menu_inline", other_menu_inline, {"lang": loc}),
        (
            "settings_menu_inline",
            settings_menu_inline,
            {"lang": loc, "beta_enrolled": 0, "beta_total": 0},
        ),
        ("admin_menu_inline", admin_menu_inline, {"lang": loc}),
        ("bot_settings_menu_inline", bot_settings_menu_inline, {"lang": loc}),
        ("auth_tokens_menu_inline", auth_tokens_menu_inline, {"lang": loc}),
        ("partner_menu_inline", partner_menu_inline, {"lang": loc}),
        ("broadcast_menu_inline", broadcast_menu_inline, {"lang": loc}),
        (
            "drops_catalog",
            drops_catalog_keyboard,
            {
                "lang": loc,
                "campaigns": [{"name": "Camp", "game_name": "Game", "id": "1"}],
            },
        ),
        (
            "drops_catalog_failed",
            drops_catalog_keyboard,
            {"lang": loc, "campaigns": []},
        ),
        (
            "drops_digest_alert",
            _digest_alert_keyboard,
            {"lang": loc},
        ),
        ("premium_gate_first", premium_gate_keyboard, {"lang": loc, "first_step": True}),
        ("premium_gate_later", premium_gate_keyboard, {"lang": loc, "first_step": False}),
        ("dest", dest_keyboard, {"lang": loc}),
        (
            "dest_bind_channel",
            dest_bind_keyboard,
            {
                "lang": loc,
                "for_channel": True,
                "bot_username": "twitchbot_game",
                "back": False,
            },
        ),
        (
            "dest_bind_group_final",
            dest_bind_keyboard,
            {
                "lang": loc,
                "for_channel": False,
                "bot_username": "twitchbot_game",
                "back": True,
            },
        ),
        (
            "dest_streamer_topic",
            dest_streamer_topic_keyboard,
            {"lang": loc, "enabled": True, "icon_emoji": "🎮"},
        ),
        ("dest_streamer_topic_icon", dest_streamer_topic_icon_keyboard, {"lang": loc}),
        (
            "dest_streamer_topic_delete",
            dest_streamer_topic_delete_keyboard,
            {"lang": loc},
        ),
        (
            "topics_support_delete",
            topics_support_delete_keyboard,
            {"lang": loc},
        ),
        (
            "topics_support_delete_intro",
            topics_support_delete_keyboard,
            {"lang": loc, "from_intro": True},
        ),
        (
            "collab_notify_mode",
            collab_notify_mode_keyboard,
            {"lang": loc, "edit_previous": False},
        ),
        (
            "collab_notify_mode_edit",
            collab_notify_mode_keyboard,
            {"lang": loc, "edit_previous": True},
        ),
        (
            "advanced_options",
            advanced_options_keyboard,
            {
                "lang": loc,
                "want_image": True,
                "want_strip": False,
                "want_ignore": False,
                "want_delay": True,
                "want_repeat": False,
                "want_delete": True,
                "want_chat": False,
                "want_buttons": True,
                "show_buttons": True,
                "show_live_remind": False,
                "show_top_donations": False,
            },
        ),
        (
            "advanced_options_upcoming",
            advanced_options_keyboard,
            {
                "lang": loc,
                "want_image": False,
                "want_strip": False,
                "want_ignore": False,
                "want_delay": False,
                "want_repeat": False,
                "want_delete": False,
                "want_chat": True,
                "want_buttons": False,
                "show_delay": False,
                "show_repeat": False,
                "show_live_remind": True,
                "want_live_remind": True,
                "show_schedule_block_repeats": True,
                "want_schedule_block_repeats": True,
                "show_schedule_cancel": True,
                "want_schedule_cancel": True,
                "show_top_donations": False,
            },
        ),
        (
            "advanced_options_end",
            advanced_options_keyboard,
            {
                "lang": loc,
                "want_image": False,
                "want_strip": False,
                "want_ignore": False,
                "want_delay": False,
                "want_repeat": False,
                "want_delete": False,
                "want_chat": False,
                "want_buttons": False,
                "show_repeat": False,
                "show_live_remind": False,
                "show_top_donations": True,
                "want_top_donations": True,
                "show_end_edit": True,
                "want_end_edit": False,
                "advanced_expanded": True,
            },
        ),
        (
            "custom_buttons",
            custom_buttons_keyboard,
            {
                "lang": loc,
                "buttons": [{"text": "Go", "url": "https://example.com"}],
            },
        ),
        ("delete_old", delete_old_keyboard, {"lang": loc}),
        ("link_preview", link_preview_keyboard, {"lang": loc}),
        ("image_position", image_position_keyboard, {"lang": loc}),
        (
            "image_position_after_only",
            image_position_keyboard,
            {"lang": loc, "allow_before": False},
        ),
        ("delay", delay_keyboard, {"lang": loc}),
        ("import_mode", import_mode_keyboard, {"lang": loc}),
        ("sync_settings", sync_settings_keyboard, {"lang": loc}),
        ("language", language_keyboard, {"lang": loc}),
        ("admin_type", admin_type_keyboard, {"lang": loc}),
        ("admin_audience", admin_other_audience_keyboard, {"lang": loc}),
        (
            "setup_done",
            setup_done_keyboard,
            {"sub_id": _SAMPLE_SUB, "lang": loc},
        ),
        (
            "edit_updated",
            edit_updated_keyboard,
            {"sub_id": _SAMPLE_SUB, "lang": loc, "show_test": True},
        ),
        ("welcome_start", welcome_start_keyboard, {"lang": loc}),
        (
            "schedule",
            schedule_keyboard,
            {"lang": loc, "schedule": {"date_page": 0, "date_offset": 0}},
        ),
        ("schedule_months", schedule_month_keyboard, {"lang": loc}),
        (
            "schedule_days",
            schedule_calendar_days_keyboard,
            {
                "lang": loc,
                "year": 2026,
                "month": 8,
                "schedule": {"date_offset": 0},
            },
        ),
        (
            "sb_schedule",
            schedule_keyboard,
            {
                "lang": loc,
                "schedule": {"date_page": 0, "date_offset": 0},
                "prefix": "sb_sched",
                "show_send_now": False,
            },
        ),
        ("stream_sched_confirm", stream_schedule_confirm_keyboard, {"lang": loc}),
        ("stream_sched_mode", stream_schedule_mode_keyboard, {"lang": loc}),
        ("stream_sched_vacation_auto", stream_schedule_vacation_auto_keyboard, {"lang": loc}),
        ("stream_sched_vacation_active", stream_schedule_vacation_active_keyboard, {"lang": loc}),
        ("stream_sched_publish", stream_schedule_publish_keyboard, {"lang": loc}),
        ("stream_sched_duration", stream_schedule_duration_keyboard, {"lang": loc}),
        ("stream_sched_day", stream_schedule_day_keyboard, {"lang": loc, "show_finish": True}),
        (
            "stream_sched_fix_day",
            stream_schedule_fix_day_keyboard,
            {"lang": loc, "dates": fix_dates},
        ),
        ("watch_cats_nav", watch_cats_nav_keyboard, {"lang": loc, "has_cats": False}),
        (
            "edit_game_options",
            edit_game_options_keyboard,
            {
                "sub_id": _SAMPLE_SUB,
                "lang": loc,
                "tags_label": "any",
                "viewers_label": "any",
                "language_label": "any",
                "exclude_mature": True,
            },
        ),
        ("whisper_alerts", whisper_alerts_keyboard, {"lang": loc, "enabled": False}),
        ("follow_monitor", follow_monitor_keyboard, {"lang": loc, "enabled": False}),
        (
            "follow_monitor_on",
            follow_monitor_keyboard,
            {
                "lang": loc,
                "enabled": True,
                "notify_follow": True,
                "notify_unfollow": False,
            },
        ),
        ("ignored_words", ignored_words_keyboard, {"lang": loc, "has_words": False}),
        (
            "ignored_words_igdb",
            ignored_words_keyboard,
            {"lang": loc, "has_words": True, "has_igdb": True, "show_igdb": True},
        ),
        (
            "ignore_igdb_pick",
            ignore_igdb_pick_keyboard,
            {
                "lang": loc,
                "candidates": [{"kind": "genre", "id": 12, "name": "RPG"}],
            },
        ),
        (
            "ignore_igdb_delete",
            ignore_igdb_delete_keyboard,
            {
                "lang": loc,
                "entries": [{"kind": "developer", "id": 1, "name": "CDPR"}],
                "selected": set(),
            },
        ),
        (
            "ignore_keywords",
            ignore_keywords_keyboard,
            {
                "lang": loc,
                "show_back": True,
                "show_cancel": True,
                "show_igdb": True,
                "has_igdb": True,
            },
        ),
        (
            "ignore_keywords_edit",
            ignore_keywords_keyboard,
            {
                "lang": loc,
                "as_cancel": True,
                "has_words": True,
                "show_igdb": True,
                "has_igdb": True,
            },
        ),
        (
            "template_strip",
            template_strip_keyboard,
            {
                "lang": loc,
                "show_back": True,
                "show_cancel": True,
                "show_stats": True,
            },
        ),
        (
            "manual_template_confirm",
            manual_template_confirm_keyboard,
            {"lang": loc},
        ),
        ("channel_dup", channel_dup_keyboard, {"lang": loc, "sub_id": _SAMPLE_SUB}),
        (
            "sys_notifications",
            sys_notifications_keyboard,
            {
                "lang": loc,
                "updates_enabled": True,
                "availability_enabled": False,
                "other_enabled": True,
                "sync_enabled": False,
                "beta_enabled": True,
            },
        ),
        (
            "premium_actions",
            premium_actions_keyboard,
            {"lang": loc, "user_id": 1, "show_gift": True},
        ),
        (
            "premium_get_free",
            premium_get_free_keyboard,
            {"lang": loc},
        ),
        (
            "premium_label_off",
            premium_label_keyboard,
            {"lang": loc, "enabled": False},
        ),
        (
            "premium_label_on",
            premium_label_keyboard,
            {"lang": loc, "enabled": True},
        ),
        (
            "premium_gift",
            premium_gift_keyboard,
            {"lang": loc, "user_id": 1},
        ),
        (
            "premium_owned",
            premium_owned_keyboard,
            {"lang": loc, "stars_cancelable": True, "feature_ids": ["alert_types"]},
        ),
        (
            "premium_refund_list",
            premium_refund_list_keyboard,
            {"lang": loc, "items": [(42, "Feature — 20 ⭐")]},
        ),
        (
            "premium_refund_confirm",
            premium_refund_confirm_keyboard,
            {"lang": loc, "purchase_id": 42},
        ),
        (
            "premium_actions_refund",
            premium_actions_keyboard,
            {
                "lang": loc,
                "user_id": 1,
                "show_refund": True,
                "show_trial": False,
                "show_plans": False,
                "show_features": False,
            },
        ),
        (
            "edit_options",
            edit_options_keyboard,
            {
                "sub_id": _SAMPLE_SUB,
                "lang": loc,
                "show_advanced": True,
                "schedule_reminder_configured": True,
                "notify_on_category_change": True,
            },
        ),
        (
            "edit_options_root",
            edit_options_keyboard,
            {
                "sub_id": _SAMPLE_SUB,
                "lang": loc,
                "show_advanced": True,
                "section": "root",
            },
        ),
        (
            "edit_options_when",
            edit_options_keyboard,
            {
                "sub_id": _SAMPLE_SUB,
                "lang": loc,
                "show_advanced": True,
                "section": "when",
                "dest_type": "channel",
            },
        ),
        ("edit_bool_preview", edit_bool_keyboard, {"sub_id": _SAMPLE_SUB, "field": "preview", "lang": loc}),
    ]
    out: list[tuple[str, InlineKeyboardMarkup]] = []
    for name, fn, kwargs in samples:
        out.append((name, fn(**kwargs)))
    return out


def _matches(patterns: list[re.Pattern[str]], callback: str) -> bool:
    return any(p.search(callback) for p in patterns)


def check_menu_button_handlers() -> None:
    src = _bot_source()
    missing: list[str] = []
    for key in _MENU_BTN_KEYS:
        if key == "beta_mode":
            if "_btn_filter(\"beta_mode\")" not in src:
                missing.append(key)
            continue
        if f'_btn_filter("{key}")' not in src:
            missing.append(key)
    for key in _WIZARD_BTN_KEYS:
        if f'_btn_filter("{key}")' not in src:
            missing.append(key)
    assert not missing, f"menu buttons without MessageHandler in bot.py: {missing}"


def check_callback_handlers() -> None:
    patterns = _callback_patterns(_bot_source())
    assert patterns, "no CallbackQueryHandler patterns found in bot.py"

    unmatched: list[str] = []
    seen: set[str] = set()

    for name, markup in _keyboard_samples():
        for cb in _callbacks_from_markup(markup):
            if cb in seen:
                continue
            seen.add(cb)
            if not _matches(patterns, cb):
                unmatched.append(f"{name}:{cb}")

    for name, cb in _EXTRA_CALLBACKS:
        if cb in seen:
            continue
        seen.add(cb)
        if not _matches(patterns, cb):
            unmatched.append(f"{name}:{cb}")

    assert not unmatched, (
        "callback_data with no matching CallbackQueryHandler pattern in bot.py:\n"
        + "\n".join(f"  - {line}" for line in sorted(unmatched))
    )


def check_callback_wiring() -> None:
    check_menu_button_handlers()
    check_callback_handlers()
