"""Handler self-checks: bot wiring, alert history, premium UI, whispers-related strings."""
import json
import re
from pathlib import Path
import os
import time
from urllib.parse import urlparse
import tempfile
from datetime import datetime, timedelta, timezone

from config import SCHEDULE_CHECK_INTERVAL, parse_admin_user_ids
from links import parse_telegram_topic_link, chat_ref_to_id
from twitch import (
    FOLLOWS_SCOPE,
    SCHEDULE_SCOPE,
    WHISPERS_SCOPE,
    filter_streams_for_watch,
    find_placeholder_typos,
    normalize_ignore_keywords,
    merge_ignore_keywords,
    normalize_watch_tags,
    pick_random_streams,
    preview_stream_title,
    render_template,
    should_ignore_stream,
    twitch_status_fingerprint,
)
from translate import build_translations, markdown_to_telegram_html, translate_text
from bot import (
    _alert_history_item_url,
    _alert_history_nav_keyboard,
    _build_alert_history_chunks,
    _edit_present_types,
    _format_alert_history_block,
    _format_twitch_status_message,
    _format_vod_timestamp,
    _format_watch_vod_suggestions,
    _help_text,
    _is_link_preview_disabled,
    _is_http_timeout,
    _is_unchanged_message_edit,
    _load_posthog_seen_report_ids,
    _message_link,
    _save_posthog_seen_report_ids,
    _parse_broadcast_recipient_ids,
    _parse_sb_edit_f_id,
    _parse_segment_start,
    _parse_watch_viewers,
    _premium_gate_text,
    _start_arg_kind,
    _twitch_vod_url,
    _vod_id_from_videos,
    _watch_channel_refs,
    import_followed_as_subscriptions,
    live_transitions,
    category_change_events,
    migrate_import_sync_subscriptions,
    needs_live_game_recheck,
    _format_pause_until,
    _user_notifications_paused,
    TWITCH_STATUS_HOST,
    TWITCH_STATUS_PAGE_URL,
)
from db import (
    AlertHistoryEntry,
    CATEGORY_WATCH_DELIVERY_DIGEST,
    SqliteDatabase,
    WATCH_MAX_FILTERS,
    WatchPrefs,
    category_watch_is_digest,
    dump_category_watch_prefs,
    dump_watch_filters,
    dump_watch_prefs,
    is_category_watch_sub,
    parse_category_watch_prefs,
    parse_watch_filters,
    parse_watch_prefs,
    watch_filter_auto_name,
    _normalize_pg_url,
    open_database,
)
from i18n import SUPPORTED_LOCALES, btn, t as tr
from health import create_pending_login_state, parse_posthog_issue_payload, pop_pending_login_state
from telegram.error import BadRequest
from premium import FEATURE_IDS
from telegram import LinkPreviewOptions, Message



def check_handlers() -> None:
    import premium as prem
    from i18n import premium_features_keyboard
    from premium import (
        apply_features_payment,
        apply_lifetime_payment,
        apply_stars_payment,
        start_trial,
    )

    # Chat fixes: callback wiring, PTB Stars typo, cancel copy, deploy polling, Other audience.
    import inspect
    from pathlib import Path as _Path

    from telegram import Bot

    import bot as bot_mod
    import main as main_mod
    from bot import _dump_broadcast_recipient_ids
    from i18n import admin_other_audience_keyboard, premium_owned_keyboard
    from premium_handlers import _premium_markup

    bot_src = _Path(__file__).resolve().parents[1].joinpath("bot.py").read_text(
        encoding="utf-8"
    )
    wizard_src = (
        _Path(__file__).resolve().parents[1].joinpath("handlers/wizard.py").read_text(
            encoding="utf-8"
        )
    )
    subscriptions_src = (
        _Path(__file__)
        .resolve()
        .parents[1]
        .joinpath("handlers/subscriptions.py")
        .read_text(encoding="utf-8")
    )
    monitoring_src = (
        _Path(__file__).resolve().parents[1].joinpath("handlers/monitoring.py").read_text(
            encoding="utf-8"
        )
    )
    assert 'pattern=r"^mtfix:\\d+$"' in bot_src
    # A stale callback answer must not skip the real conversation entry.
    import asyncio as _callback_asyncio
    from telegram.error import BadRequest as _CallbackBadRequest
    from types import SimpleNamespace as _CallbackNamespace
    from unittest.mock import AsyncMock as _CallbackAsyncMock

    async def _run_menu_bot_settings_entry(answer):
        query = _CallbackNamespace(
            answer=_CallbackAsyncMock(side_effect=answer),
            edit_message_text=_CallbackAsyncMock(),
        )
        handler = _CallbackAsyncMock(return_value=17)
        update = _CallbackNamespace(callback_query=query)
        try:
            result = await bot_mod._ack_menu_bot_settings_then(handler)(update, None)
        except _CallbackBadRequest as exc:
            result = exc
        return result, handler, query

    _stale_answer = _CallbackBadRequest(
        "Query is too old and response timeout expired or query id is invalid"
    )
    _result, _handler, _query = _callback_asyncio.run(
        _run_menu_bot_settings_entry(_stale_answer)
    )
    assert _result == 17
    _handler.assert_awaited_once()
    _query.edit_message_text.assert_awaited_once_with("✓")

    _result, _handler, _query = _callback_asyncio.run(
        _run_menu_bot_settings_entry(_CallbackBadRequest("Chat not found"))
    )
    assert isinstance(_result, _CallbackBadRequest)
    assert str(_result) == "Chat not found"
    _handler.assert_not_awaited()
    _query.edit_message_text.assert_not_awaited()

    _result, _handler, _query = _callback_asyncio.run(
        _run_menu_bot_settings_entry(None)
    )
    assert _result == 17
    _handler.assert_awaited_once()
    _query.edit_message_text.assert_awaited_once_with("✓")

    assert "start_manual_template_setup" in bot_src
    assert "cancel_feat:.+" in bot_src
    assert "cancel_channel:.+" in bot_src
    assert "owned|" in bot_src
    # Bot API has no getForumTopic; 404 is mapped to PTB InvalidToken.
    assert "getForumTopic" not in bot_src
    # Edit ignore-keywords: single inline Cancel (no reply pulse / no junk carrier).
    # Stop before category-filter helpers (they sit between ignore start/receive).
    edit_ignore_chunk = subscriptions_src.split(
        "async def start_edit_ignore_keywords", 1
    )[1].split("async def start_edit_category_filter", 1)[0]
    assert "as_cancel=True" in edit_ignore_chunk
    assert "_pulse_wizard_keyboard" not in edit_ignore_chunk
    assert "edit_message_reply_markup" not in edit_ignore_chunk
    assert "_wizard(" not in edit_ignore_chunk
    assert "has_words=has_keywords" in edit_ignore_chunk
    receive_edit_ignore_chunk = subscriptions_src.split(
        "async def receive_edit_ignore_keywords", 1
    )[1].split("async def receive_edit_ignore_keywords_skip", 1)[0]
    assert "merge_ignore_keywords" in receive_edit_ignore_chunk
    assert 'ignore_keywords:(skip|clear)' in bot_src or "ignore_keywords:(skip|clear)$" in bot_src
    # Create ignore-keywords: inline Back/Cancel (no reply pulse).
    create_ignore_chunk = wizard_src.split("async def _go_ignore_keywords_prompt", 1)[1].split(
        "async def _go_link_preview_prompt", 1
    )[0]
    assert "show_back=True" in create_ignore_chunk
    assert "show_cancel=True" in create_ignore_chunk
    assert "_pulse_wizard_keyboard" not in create_ignore_chunk
    assert 'ignore_keywords:back"' in bot_src or "ignore_keywords:back$" in bot_src
    assert "receive_ignore_keywords_back" in bot_src
    # Global ignored-words settings: inline Cancel only (no reply pulse).
    settings_src = (
        _Path(__file__).resolve().parents[1].joinpath("handlers/settings.py").read_text(
            encoding="utf-8"
        )
    )
    global_ignore_chunk = settings_src.split(
        "async def _show_ignored_words_screen", 1
    )[1].split("async def open_settings_menu", 1)[0]
    assert "_pulse_wizard_keyboard" not in global_ignore_chunk
    assert "ignored_words_keyboard" in global_ignore_chunk
    assert "has_igdb" in global_ignore_chunk
    start_ignore_chunk = settings_src.split("async def start_ignored_words", 1)[1].split(
        "async def receive_ignored_words", 1
    )[0]
    assert "_show_ignored_words_screen" in start_ignore_chunk
    assert "start_ignore_igdb" in settings_src
    assert "GLOBAL_IGNORE_IGDB" in bot_src
    assert "ignored_words:igdb" in bot_src
    assert "drop_pending_updates=False" in inspect.getsource(main_mod.main)
    assert "mark_ready()" in bot_src
    assert "register_health_probes" in bot_src
    assert "note_check_streams_ok" in Path("handlers/notifications.py").read_text(
        encoding="utf-8"
    )
    assert "premium_payment_unknown_payload" in Path("premium_handlers.py").read_text(
        encoding="utf-8"
    )
    mon = Path("handlers/monitoring.py").read_text(encoding="utf-8")
    assert "delivered" in mon and "premium digest undelivered" in mon
    assert "_is_unchanged_message_edit(err)" in bot_src or (
        "_is_unchanged_message_edit(err)" in monitoring_src
    )
    assert "_is_stale_callback_query(err)" in bot_src
    # Interactive reply while user blocked the bot → soft-fail, not PostHog noise.
    eh_src = inspect.getsource(bot_mod.error_handler)
    assert "_is_user_blocked_error" in eh_src
    assert "apply_user_blocked" in eh_src
    assert "posthog_seen_reports.json" in monitoring_src
    ptb_edit = inspect.getsource(Bot.edit_user_star_subscription)
    # PTB internals naming may differ slightly across versions:
    # - older: editUserStarSubscription
    # - newer: editUserStartSubscription (typo preserved in method plumbing)
    assert (
        "editUserStarSubscription" in ptb_edit
        or "editUserStartSubscription" in ptb_edit
    )
    # Edited posts: a channel edit arrives as edited_channel_post, never as
    # edited_message, so the bot must handle both update types.
    import asyncio as _edit_asyncio
    from types import SimpleNamespace as _EditSN
    from unittest.mock import patch as _edit_patch

    from handlers.post_edits import edited_post, track_post_edit

    assert "filters.UpdateType.EDITED_CHANNEL_POST" in bot_src
    channel_edit = _EditSN(
        update_id=1,
        edited_message=None,
        edited_channel_post=_EditSN(
            message_id=5,
            from_user=None,
            sender_chat=_EditSN(id=-100123),
            edit_date=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        ),
        effective_chat=_EditSN(id=-100123, type="channel", title="Chan"),
    )
    assert edited_post(channel_edit)[1] is True
    edit_ctx = _EditSN(
        application=_EditSN(bot_data={"db": _EditSN(user_exists=lambda uid: False)})
    )
    with _edit_patch("handlers.post_edits.analytics.capture") as edit_capture:
        _edit_asyncio.run(track_post_edit(channel_edit, edit_ctx))
    edit_call = edit_capture.call_args
    assert edit_call.args[0] is None
    assert edit_call.args[1] == "post_edited"
    edit_props = edit_call.args[2]
    assert edit_props["chat_id"] == -100123 and edit_props["message_id"] == 5
    assert edit_props["chat_type"] == "channel"
    assert edit_props["is_channel_post"] is True
    assert edit_props["edit_date"].startswith("2026-01-02T03:04")
    group_edit = _EditSN(
        update_id=2,
        edited_message=_EditSN(
            message_id=6,
            from_user=_EditSN(id=42, username="admin", is_bot=False),
            sender_chat=None,
            edit_date=datetime(2026, 1, 2, 3, 5, tzinfo=timezone.utc),
        ),
        edited_channel_post=None,
        effective_chat=_EditSN(id=-100777, type="supergroup", title="Group"),
    )
    known_ctx = _EditSN(
        application=_EditSN(
            bot_data={"db": _EditSN(user_exists=lambda uid: int(uid) == 42)}
        )
    )
    with _edit_patch("handlers.post_edits.analytics.capture") as edit_capture:
        _edit_asyncio.run(track_post_edit(group_edit, known_ctx))
    assert edit_capture.call_args.args[0] == 42
    assert edit_capture.call_args.args[2]["editor_known_user"] is True
    assert edit_capture.call_args.args[2]["editor_username"] == "admin"
    ph_src = _Path(__file__).resolve().parents[1].joinpath(
        "premium_handlers.py"
    ).read_text(encoding="utf-8")
    assert "edit_user_star_subscription(" in ph_src
    assert "editUserStartSubscription" not in ph_src
    cancel_block = ph_src.split('if action == "cancel":', 1)[1].split(
        'if action == "marfapr":', 1
    )[0]
    feat_cancel_block = ph_src.split(
        'if data.startswith("premium:cancel_feat:")', 1
    )[1].split('if data.startswith("premium:cancel_channel:")', 1)[0]
    channel_cancel_block = ph_src.split(
        'if data.startswith("premium:cancel_channel:")', 1
    )[1].split('if data.startswith("premium:cancel_reason:")', 1)[0]
    cancel_reason_block = ph_src.split(
        'if data.startswith("premium:cancel_reason:")', 1
    )[1].split('if data == "premium:feat_pay":', 1)[0]
    assert 't("import_failed"' not in cancel_block
    assert "premium_cancel_reason_ask" in cancel_block
    assert "premium_cancel_reason_ask" in feat_cancel_block
    assert "premium_cancel_reason_ask" in channel_cancel_block
    assert "_execute_premium_cancel" in cancel_reason_block
    assert 't(err, lang)' in cancel_reason_block
    assert '"premium_cancel_failed"' in ph_src
    assert "set_premium_channel_canceled" in ph_src
    assert "premium_cancel_reason" in cancel_reason_block
    assert "premium_cancel_reason_other_ask" in cancel_reason_block
    assert "_AWAITING_CANCEL_REASON" in cancel_reason_block
    assert "cancel_reason_wiz_text" in ph_src
    assert "reason_text" in ph_src
    channel_pay_block = ph_src.split('if action == "channel_pay":', 1)[1].split(
        "async def complete_premium_channel_oauth", 1
    )[0]
    assert "subscription_period=prem.stars_period()" in channel_pay_block
    assert "subscription_period=None" not in channel_pay_block
    # User cancel = stop auto-renew only; never refund Stars.
    assert "refund_star_payment" not in cancel_block
    assert "refund_star_payment" not in feat_cancel_block
    assert "refund_star_payment" not in channel_cancel_block
    assert "refund_star_payment" not in cancel_reason_block
    cancel_helper = ph_src.split(
        "async def _cancel_telegram_star_subscription", 1
    )[1].split("async def ", 1)[0]
    assert "refund_star_payment" not in cancel_helper
    assert "edit_user_star_subscription(" in cancel_helper
    # User refund uses refund_star_payment; cancel / auto-renew paths must not.
    assert 'data.startswith("premium:refund_yes:")' in ph_src
    refund_yes_block = ph_src.split(
        'if data.startswith("premium:refund_yes:"):', 1
    )[1].split("if data.startswith(", 1)[0]
    assert "refund_star_payment" in refund_yes_block
    assert "set_premium_purchase_user_refund" in refund_yes_block
    assert "async def refunded_premium_payment" in ph_src
    assert "revoke_premium_for_charge" in ph_src
    assert "premium_refund_intro" in ph_src
    assert "USER_REFUND_WINDOW_SEC" in ph_src or "user_has_refundable_premium" in ph_src
    prem_src = _Path(__file__).resolve().parents[1].joinpath("premium.py").read_text(
        encoding="utf-8"
    )
    assert "refund_star_payment" not in prem_src
    assert "admin_refund_charge" not in prem_src
    assert "refundStarPayment" not in prem_src
    assert "USER_REFUND_WINDOW_SEC" in prem_src
    assert "user_refund" in prem_src
    bot_src_full = _Path(__file__).resolve().parents[1].joinpath("bot.py").read_text(
        encoding="utf-8"
    )
    assert "admin_refund" not in bot_src_full
    assert "refund_pick:" in bot_src_full
    assert "filters.StatusUpdate.REFUNDED_PAYMENT" in bot_src_full
    assert "refunded_premium_payment_router" in bot_src_full
    assert tr("btn_premium_refund", "ru")
    assert tr("btn_premium_refund", "en")
    assert "трёх дней" in tr("premium_refund_intro", "ru") or "трех дней" in tr(
        "premium_refund_intro", "ru"
    )
    assert "15%" in tr("premium_refund_intro", "ru")
    assert "{name}" in tr("premium_refund_confirm", "ru")
    assert "filters.StatusUpdate.PINNED_MESSAGE" in bot_src_full
    assert "delete_bot_pin_service_message" in bot_src_full
    assert "premium_cancel_done" in ph_src
    assert "set_premium_feature_canceled" in ph_src
    assert "clear_premium_feature" not in feat_cancel_block
    assert "{until}" in tr("premium_cancel_done", "ru")
    assert "{until}" in tr("premium_cancel_done", "en")
    assert tr("premium_cancel_failed", "ru")
    assert tr("premium_pay_failed", "ru")
    assert "Twitch" not in tr("premium_cancel_done", "ru")
    assert "Twitch" not in tr("premium_pay_failed", "ru")
    assert "снята" not in tr("premium_cancel_done", "ru").lower()
    assert "Автопродление подписки отключено" in tr("premium_cancel_done", "ru")
    assert "автопродление выкл" in tr("premium_feat_line_canceled", "ru")
    assert "Stars" not in tr("premium_status_stars", "ru")
    assert "Stars" not in tr("premium_status_stars_canceled", "ru")
    assert "Stars" not in tr("premium_owned_stars", "ru")
    assert "Stars" not in tr("premium_owned_stars_canceled", "ru")
    assert "Stars" not in btn("premium_cancel_stars", "ru")
    aud_cb = {
        b.callback_data
        for row in admin_other_audience_keyboard("ru").inline_keyboard
        for b in row
        if b.callback_data
    }
    assert aud_cb == {"admin_audience:ids", "admin_audience:all", "admin_audience:cancel"}
    assert tr("broadcast_audience_ids", "ru") == "Указать ID"
    assert tr("broadcast_audience_all", "ru") == "Разослать всем"
    owned_kb = premium_owned_keyboard(
        "ru",
        stars_cancelable=True,
        feature_ids=["alert_types"],
        channel_cancelable=[("42", "Streamer")],
    )
    owned_cb = {
        b.callback_data
        for row in owned_kb.inline_keyboard
        for b in row
        if b.callback_data
    }
    assert "premium:cancel" in owned_cb
    assert "premium:cancel_feat:alert_types" in owned_cb
    assert "premium:cancel_channel:42" in owned_cb
    assert _dump_broadcast_recipient_ids([9, 9, 8, "x"]) == "9,8"

    with tempfile.TemporaryDirectory() as d:
        db = SqliteDatabase(Path(d) / "pay_btns.db")
        db.upsert_user(249097744)
        kb_no_alert = _premium_markup(
            db, 249097744, "ru", free_chat=True, force_free=False
        )
        if kb_no_alert is not None:
            cb_no = {
                b.callback_data
                for row in kb_no_alert.inline_keyboard
                for b in row
                if b.callback_data
            }
            assert "premium:month" not in cb_no
            assert "premium:trial" not in cb_no
            assert "premium:features" in cb_no
        db.add_alert_history(
            249097744,
            subscription_id=None,
            twitch_username="x",
            alert_type="live",
            message_text="hi",
        )
        kb = _premium_markup(
            db, 249097744, "ru", free_chat=True, force_free=False
        )
        assert kb is not None
        callbacks = {
            b.callback_data
            for row in kb.inline_keyboard
            for b in row
            if b.callback_data
        }
        assert "premium:month" in callbacks
        apply_features_payment(
            db,
            249097744,
            feature_ids=["alert_types"],
            charge_id="stx_test",
            until_unix=10**12,
            stars_paid=1,
        )
        assert prem.is_premium(db, 249097744)
        assert not prem.get_status(db, 249097744).has_full_plan
        assert db.get_bot_stats().premium_paid == 1
        assert not prem.has_feature_sync(db, 249097744, "extra_alerts")
        assert prem.can_enable_more(db, 249097744) is True
        # Cancel renew: keep access until expiry; block repurchase.
        db.set_premium_feature_canceled(249097744, "alert_types")
        st_c = prem.get_status(db, 249097744)
        assert st_c.feature_active("alert_types")
        assert st_c.is_feature_canceled("alert_types")
        assert not st_c.feature_cancelable("alert_types")
        assert db.get_bot_stats().premium_paid == 1
        kb_c = _premium_markup(
            db, 249097744, "ru", free_chat=False, force_free=False
        )
        assert kb_c is not None
        cb_c = {
            b.callback_data
            for row in kb_c.inline_keyboard
            for b in row
            if b.callback_data
        }
        # Plans stay visible with à la carte; pay is blocked in the handler.
        assert "premium:month" in cb_c
        assert "premium:features" in cb_c
        assert "premium:owned" in cb_c
        from premium_handlers import _plan_pay_blocked_by_features_text

        blocked = _plan_pay_blocked_by_features_text(
            "ru", prem.get_status(db, 249097744)
        )
        assert blocked is not None
        assert "Полный план сейчас недоступен" in blocked
        assert "доступна с" in blocked
        assert "Инвайт-ссылки" not in blocked
        # Canceled → feature line may say «автопродление выкл», but not the renew warn.
        assert "Пока включено автопродление" not in blocked
        db.clear_premium_feature(249097744, "alert_types")
        assert not prem.get_status(db, 249097744).feature_active("alert_types")
        assert db.get_bot_stats().premium_paid == 0
        apply_features_payment(
            db,
            249097744,
            feature_ids=["alert_types"],
            charge_id="stx_test2",
            until_unix=10**12,
            stars_paid=1,
        )
        assert prem.can_enable_more(db, 249097744) is True
        db2 = SqliteDatabase(Path(d) / "perm_not_paid.db")
        db2.upsert_user(1)
        db2.set_premium_permanent(1, True)
        assert db2.get_bot_stats().premium_paid == 0
        for i in range(5):
            db.add_subscription(
                owner_id=249097744,
                twitch_username=f"lim{i}",
                twitch_user_id=str(9000 + i),
                message_template="x",
                dest_type="dm",
                chat_id=249097744,
                thread_id=None,
            )
        assert prem.can_enable_more(db, 249097744) is False
        assert prem.is_promo_channel("marfapr") is True
        assert prem.is_promo_channel("https://twitch.tv/Other") is False
        assert prem.is_promo_channel("paidstreamer", db) is False
        db.upsert_premium_channel(
            twitch_user_id="pc1",
            twitch_login="PaidStreamer",
            display_name="Paid Streamer",
            owner_telegram_id=1,
            charge_id="ch_test",
            until_unix=int(time.time()) + 86400,
        )
        assert prem.is_promo_channel("paidstreamer", db) is True
        assert "paidstreamer" in prem.list_promo_channel_logins(db)
        assert prem.can_enable_more(db, 249097744, twitch_username="paidstreamer") is True
        assert prem.has_feature_sync(db, 249097744, "delay", channel="paidstreamer")
        assert prem.can_enable_more(db, 249097744, twitch_username="marfapr") is True
        assert prem.has_feature_sync(db, 249097744, "alert_types", channel="marfapr")
        assert prem.has_feature_sync(db, 249097744, "delay", channel="MarfaPR")
        import asyncio as _asyncio
        import demo_mode as _demo
        from unittest.mock import AsyncMock as _AsyncMock

        _demo.activate(249097744)
        try:
            _bot = _AsyncMock()
            assert _asyncio.run(
                prem.has_feature(
                    _bot, db, 249097744, "alert_types", channel="marfapr"
                )
            )
            assert _asyncio.run(
                prem.has_feature(
                    _bot, db, 249097744, "alert_types", channel="paidstreamer"
                )
            )
            assert not _asyncio.run(
                prem.has_feature(
                    _bot, db, 249097744, "alert_types", channel="other"
                )
            )
            assert not _asyncio.run(prem.has_premium(_bot, db, 249097744))
            db.upsert_user(56)
            assert _asyncio.run(
                prem.has_feature(_bot, db, 56, "alert_types", channel="marfapr")
            )
            assert not _asyncio.run(
                prem.has_feature(_bot, db, 56, "alert_types", channel="other")
            )
        finally:
            _demo.deactivate(249097744)
        assert not prem.has_feature_sync(db, 249097744, "delay", channel="other")
        assert prem.chat_send_unlimited(db, 249097744, broadcaster_login="marfapr")
        assert prem.chat_send_unlimited(db, 249097744, broadcaster_login="other")
        # Promo channel does not consume free active slots.
        db.add_subscription(
            owner_id=249097744,
            twitch_username="marfapr",
            twitch_user_id="promo1",
            message_template="x",
            dest_type="dm",
            chat_id=249097744,
            thread_id=None,
            enabled=True,
        )
        assert prem.active_subscription_slots(db, 249097744).remaining == 0
        assert prem.can_enable_more(db, 249097744) is False
        assert prem.can_enable_more(db, 249097744, twitch_username="marfapr") is True
        kb2 = _premium_markup(
            db, 249097744, "ru", free_chat=True, force_free=False
        )
        assert kb2 is not None
        cb2 = {
            b.callback_data
            for row in kb2.inline_keyboard
            for b in row
            if b.callback_data
        }
        # Plans stay visible; the handler blocks pay until features expire.
        assert "premium:month" in cb2
        assert "premium:features" in cb2
        assert "premium:owned" in cb2
        assert "alert_types" not in {
            (b.callback_data or "").split(":")[-1]
            for row in premium_features_keyboard(
                "ru",
                set(),
                user_id=249097744,
                owned={"alert_types"},
            ).inline_keyboard
            for b in row
            if (b.callback_data or "").startswith("premium:feat_toggle:")
        }
        purchasable = set(prem.purchasable_feature_ids())
        assert "stream_chat" not in purchasable
        assert "deleted_subscriptions_cart" in purchasable
        assert "alert_history" in purchasable
        toggle_ids = {
            (b.callback_data or "").split(":")[-1]
            for row in premium_features_keyboard(
                "ru", set(), user_id=249097744, owned=set()
            ).inline_keyboard
            for b in row
            if (b.callback_data or "").startswith("premium:feat_toggle:")
        }
        assert "stream_chat" not in toggle_ids
        assert "deleted_subscriptions_cart" in toggle_ids
        db.upsert_user(2)
        from unittest.mock import patch

        # Gift Premium is GA: free-chat still gets a gift-only keyboard.
        kb_gift = _premium_markup(db, 2, "ru", free_chat=True, force_free=False)
        assert kb_gift is not None
        assert kb_gift.inline_keyboard[-1][0].callback_data == "premium:gift"
        with patch(
            "handlers.premium_gift.gift_enabled", return_value=False
        ):
            assert (
                _premium_markup(db, 2, "ru", free_chat=True, force_free=False)
                is None
            )
        from i18n import premium_gift_keyboard

        gkb = premium_gift_keyboard("ru", user_id=2)
        g_cbs = [
            b.callback_data
            for row in gkb.inline_keyboard
            for b in row
            if b.callback_data
        ]
        assert g_cbs == [
            "premium:gift_month",
            "premium:gift_year",
            "premium:gift_life",
            "premium:feat_back",
        ]
        assert tr("btn_premium_gift", "ru")
        assert tr("beta_feat_gift_premium", "ru")
    from premium_handlers import premium_benefits_text

    _pt = tr(
        "premium_title",
        "ru",
        benefits=premium_benefits_text("ru"),
        channel="marfapr",
        status="s",
    )
    assert "Основные возможности" in _pt
    assert "Продвинутые настройки" in _pt
    assert "Отдельный топик в личке на стримера" in _pt
    assert "мини-приложении" not in _pt
    assert "Реклама канала" in _pt
    assert "рекомендация" in _pt
    # Full plan: main FEATURE_IDS as bullets; advanced_mode expanded under its section.
    for fid in FEATURE_IDS:
        if prem.premium_feature_in_unreleased_beta(fid):
            continue
        assert tr(prem.feature_desc_key(fid), "ru", free_limit=5)
        if fid == "advanced_mode":
            continue
        label = tr(prem.feature_label_key(fid), "ru", free_limit=5)
        assert f"• {label}" in _pt
    assert tr("btn_premium", "en")
    assert "Пробный" in tr("btn_premium_trial", "ru") or "триал" in tr(
        "btn_premium_trial", "ru"
    ).lower() or "Пробный" in tr("btn_premium_trial", "ru")
    from i18n import (
        PREMIUM_STARS_CARD_URL,
        premium_actions_keyboard,
        premium_invoice_link_keyboard,
    )

    ru_kb = premium_actions_keyboard("ru", show_trial=True, user_id=1)
    ru_first = ru_kb.inline_keyboard[0][0]
    assert ru_first.text == tr("btn_premium_buy_stars_card", "ru")
    assert ru_first.url == PREMIUM_STARS_CARD_URL
    assert ru_kb.inline_keyboard[1][0].callback_data == "premium:trial"
    assert ru_kb.inline_keyboard[2][0].callback_data == "premium:get_free"
    en_kb = premium_actions_keyboard("en", show_trial=True, user_id=1)
    assert en_kb.inline_keyboard[0][0].callback_data == "premium:trial"
    assert en_kb.inline_keyboard[1][0].callback_data == "premium:get_free"
    assert all(not (b.url or "").startswith("https://donatov.net/") for row in en_kb.inline_keyboard for b in row)
    ru_inv = premium_invoice_link_keyboard(
        "ru", pay_label=tr("btn_premium_pay", "ru"), pay_url="https://t.me/$x"
    )
    assert ru_inv.inline_keyboard[0][0].text == tr("btn_premium_buy_stars_card", "ru")
    assert ru_inv.inline_keyboard[0][0].url == PREMIUM_STARS_CARD_URL
    assert ru_inv.inline_keyboard[1][0].url == "https://t.me/$x"
    en_inv = premium_invoice_link_keyboard(
        "en", pay_label=tr("btn_premium_pay", "en"), pay_url="https://t.me/$x"
    )
    assert len(en_inv.inline_keyboard) == 1
    assert en_inv.inline_keyboard[0][0].url == "https://t.me/$x"
    with tempfile.TemporaryDirectory() as d:
        db = SqliteDatabase(Path(d) / "premium.db")
        db.upsert_user(1)
        assert not prem.is_premium(db, 1)
        apply_stars_payment(
            db,
            1,
            charge_id="chg",
            until_unix=int(
                (datetime.now(timezone.utc) + timedelta(days=40)).timestamp()
            ),
        )
        assert prem.is_premium(db, 1)
        assert db.count_enabled_subscriptions(1) == 0
        assert db.count_stars_payers_since(datetime.now(timezone.utc) - timedelta(days=1)) == 1
        assert (
            db.count_stars_payers_between(
                datetime.now(timezone.utc) - timedelta(days=1),
                datetime.now(timezone.utc) + timedelta(days=1),
            )
            == 1
        )
        assert (
            db.count_stars_payers_between(
                datetime.now(timezone.utc) + timedelta(days=1),
                datetime.now(timezone.utc) + timedelta(days=2),
            )
            == 0
        )
        # Status helper: free-chat maps to permanent wording without naming the chat
        from premium_handlers import _status_text

        assert "пожизненный премиум" in _status_text(db, 2, "ru", free_chat=True)
        assert "Покупка новых тарифов" in _status_text(db, 2, "ru", free_chat=True)
        assert "бесплатный план" in _status_text(db, 2, "ru", free_chat=False)
        assert "Покупка новых тарифов" not in _status_text(db, 2, "ru", free_chat=False)
        assert "бесплатный план" in _status_text(
            db, 1, "ru", force_free=True
        )
        # Active Stars with auto-renew → no buy-after note.
        assert "Покупка новых тарифов" not in _status_text(db, 1, "ru")
        db.set_premium_stars_canceled(1, True)
        canceled_status = _status_text(db, 1, "ru")
        assert "автопродление выкл" in canceled_status
        assert "Покупка новых тарифов" in canceled_status
        assert "<b>" in tr("premium_buy_after_current", "ru")
        assert "<b>" in tr("premium_buy_after_current", "en")
        db.set_premium_stars_canceled(1, False)
        from premium_handlers import _premium_markup

        assert _premium_markup(db, 2, "ru", free_chat=False, force_free=False) is not None
        kb_fc = _premium_markup(db, 2, "ru", free_chat=True, force_free=False)
        assert kb_fc is not None
        assert kb_fc.inline_keyboard[-1][0].callback_data == "premium:gift"
        assert _premium_markup(db, 1, "ru", free_chat=False, force_free=True) is not None
        import demo_mode as dm
        from premium_handlers import (
            _blocks_feature_purchase,
            _blocks_plan_purchase,
            _demo_force_free,
        )

        # Stars/full plan blocks real purchases; demo force-free must not.
        assert _demo_force_free(1) is False
        assert _blocks_plan_purchase(db, 1) is True
        assert _blocks_feature_purchase(db, 1) is True
        dm.activate(1)
        assert _demo_force_free(1) is True
        assert _blocks_plan_purchase(db, 1) is False
        assert _blocks_feature_purchase(db, 1) is False
        assert "бесплатный план" in _status_text(db, 1, "ru", force_free=True)
        dm.deactivate(1)
        assert _blocks_plan_purchase(db, 1) is True
        # Free user (no plan) can purchase.
        db.upsert_user(55)
        assert _blocks_plan_purchase(db, 55) is False
        assert _blocks_feature_purchase(db, 55) is False
        # À la carte with autorenew: plans blocked + renew hint in copy.
        db.upsert_user(56)
        db.add_alert_history(
            56,
            subscription_id=None,
            twitch_username="y",
            alert_type="live",
            message_text="hi",
        )
        until_feat = int(
            (datetime.now(timezone.utc) + timedelta(days=10)).timestamp()
        )
        apply_features_payment(
            db,
            56,
            feature_ids=["advanced_mode"],
            charge_id="stx_alacarte",
            until_unix=until_feat,
            stars_paid=20,
        )
        assert _blocks_plan_purchase(db, 56) is True
        kb56 = _premium_markup(db, 56, "ru", free_chat=False, force_free=False)
        assert kb56 is not None
        assert any(
            b.callback_data == "premium:month"
            for row in kb56.inline_keyboard
            for b in row
        )
        from premium_handlers import (
            _plan_pay_blocked_by_features_text as _blocked_feat_text,
        )

        renew_txt = _blocked_feat_text("ru", prem.get_status(db, 56))
        assert renew_txt is not None
        assert "автопродление" in renew_txt.lower()
        assert "Полный план сейчас недоступен" in renew_txt
        dm.deactivate(1)

    with tempfile.TemporaryDirectory() as d:
        db = SqliteDatabase(Path(d) / "trial.db")
        db.upsert_user(50)
        sid = db.add_subscription(
            50,
            "x",
            "1",
            "hi",
            "dm",
            50,
            None,
            enabled=True,
            notify_on_live=True,
        )
        ok, reason = start_trial(db, 50)
        assert ok and reason == "started"
        assert prem.is_premium(db, 50)
        st_trial = prem.get_status(db, 50)
        assert st_trial.trial_active and st_trial.has_full_plan
        # Full plan unlocks every FEATURE_IDS entry (not only is_premium).
        for fid in prem.FEATURE_IDS:
            assert prem.has_feature_sync(db, 50, fid), fid
        for fid in ("ignore_keywords", "delay", "repeat", "delete_prev", "pin_message", "custom_buttons"):
            assert prem.has_feature_sync(db, 50, fid), fid
        assert prem.active_subscription_slots(db, 50).unlimited is True
        ok2, reason2 = start_trial(db, 50)
        assert not ok2 and reason2 == "active"
        # Force expire: features close by clock; ensure_trial_expired pauses subs.
        db.set_premium_trial(50, until_unix=1, used=True)
        assert not prem.get_status(db, 50).trial_active
        assert not prem.get_status(db, 50).has_full_plan
        for fid in prem.FEATURE_IDS:
            assert not prem.has_feature_sync(db, 50, fid), fid
        assert db.get_subscription(sid, 50).enabled is True  # pause is lazy
        assert prem.ensure_trial_expired(db, 50) is True
        sub = db.get_subscription(sid, 50)
        assert sub is not None
        assert sub.enabled is False
        assert sub.trial_paused is True
        assert prem.get_status(db, 50).trial_until == 0
        assert prem.active_subscription_slots(db, 50).unlimited is False
        assert prem.is_live_only_alert(sub)
        end_sid = db.add_subscription(
            50,
            "endchan",
            "99",
            "hi",
            "dm",
            50,
            None,
            enabled=False,
            notify_on_live=False,
            notify_on_end=True,
        )
        end_sub = db.get_subscription(end_sid, 50)
        assert end_sub is not None
        assert not prem.is_live_only_alert(end_sub)
        assert prem.alert_type_entitled_sync(db, 50, end_sub) is False
        assert prem.alert_type_entitled_sync(db, 50, sub) is True
        apply_features_payment(
            db,
            50,
            feature_ids=["alert_types"],
            charge_id="stx_end_types",
            until_unix=10**12,
            stars_paid=1,
        )
        assert prem.alert_type_entitled_sync(db, 50, end_sub) is True
        db.clear_premium_feature(50, "alert_types")
        assert prem.alert_type_entitled_sync(db, 50, end_sub) is False
        # Expiry sweep: expired alert_types pauses enabled non-live alerts.
        apply_features_payment(
            db,
            50,
            feature_ids=["alert_types"],
            charge_id="stx_end_exp",
            until_unix=1,
            stars_paid=1,
        )
        db.toggle_subscription(end_sid, 50)
        assert db.get_subscription(end_sid, 50).enabled is True
        assert prem.pause_unentitled_subscriptions(db, 50) >= 1
        assert db.get_subscription(end_sid, 50).enabled is False
        assert not prem.get_status(db, 50).feature_active("alert_types")
        # Over free active cap without extra_alerts → excess paused.
        cap_owner = 55
        db.upsert_user(cap_owner)
        live_ids = []
        for i in range(prem.free_active_limit() + 1):
            live_ids.append(
                db.add_subscription(
                    cap_owner,
                    f"cap{i}",
                    str(5000 + i),
                    "hi",
                    "dm",
                    cap_owner,
                    None,
                    enabled=True,
                    notify_on_live=True,
                )
            )
        assert prem.pause_unentitled_subscriptions(db, cap_owner) >= 1
        still_on = sum(
            1
            for sid in live_ids
            if db.get_subscription(sid, cap_owner).enabled
        )
        assert still_on == prem.free_active_limit()
        # Stars grace still entitled: expired stars_until + active grace is not a pause candidate.
        grace_owner = 56
        db.upsert_user(grace_owner)
        db.add_subscription(
            grace_owner,
            "gracechan",
            "56",
            "hi",
            "dm",
            grace_owner,
            None,
            enabled=True,
            notify_on_live=True,
        )
        now_ts = int(time.time())
        db.set_premium_stars(
            grace_owner,
            charge_id="stx_grace",
            until_unix=now_ts - 10,
            canceled=True,
            touch_paid_at=False,
        )
        db.set_premium_stars_grace_until(grace_owner, now_ts + 3600)
        assert grace_owner not in prem._unentitled_candidate_user_ids(db)
        db.set_premium_stars_grace_until(grace_owner, now_ts - 10)
        assert grace_owner in prem._unentitled_candidate_user_ids(db)
        # Background expire_unentitled_alerts: thread offload + enabled-owners only.
        import asyncio as _asyncio
        import inspect as _insp

        _exp_src = _insp.getsource(prem.expire_unentitled_alerts)
        assert "asyncio.to_thread" in _exp_src
        assert "_unentitled_candidate_user_ids" in _exp_src
        assert "raise_on_timeout" in _exp_src
        assert "_EXPIRE_UNENTITLED_BUDGET_SEC" in _exp_src
        assert "get_notify_user_ids" not in _insp.getsource(
            prem._unentitled_candidate_user_ids
        )
        assert hasattr(db, "get_owners_with_enabled_subscriptions")
        owners_on = db.get_owners_with_enabled_subscriptions()
        assert cap_owner in owners_on
        # Re-enable one over-cap row and sweep via async path (no free-chat).
        over_sid = next(
            sid for sid in live_ids if not db.get_subscription(sid, cap_owner).enabled
        )
        db.toggle_subscription(over_sid, cap_owner)
        assert db.get_subscription(over_sid, cap_owner).enabled is True

        async def _sweep() -> int:
            from unittest.mock import AsyncMock, MagicMock, patch

            bot = MagicMock()
            bot.get_chat_member = AsyncMock(side_effect=AssertionError("unused"))
            with patch("premium.FREE_CHAT_ID", None):
                return await prem.expire_unentitled_alerts(bot, db)

        assert _asyncio.run(_sweep()) >= 1
        assert (
            sum(1 for sid in live_ids if db.get_subscription(sid, cap_owner).enabled)
            == prem.free_active_limit()
        )

        # Budget: leave leftover candidates for next tick (no hang past CHECK_INTERVAL).
        # Timeout on free-chat check: skip user this tick (do not pause).
        async def _budget_and_timeout() -> None:
            from unittest.mock import AsyncMock, MagicMock, patch

            prem._FREE_CHAT_CACHE.clear()

            async def _hang(*_a, **_k):
                await _asyncio.sleep(1.0)

            bot = MagicMock()
            bot.get_chat_member = AsyncMock(side_effect=_hang)
            pause = MagicMock(side_effect=AssertionError("must not pause on timeout"))
            with (
                patch("premium.FREE_CHAT_ID", -100),
                patch("premium._EXPIRE_UNENTITLED_BUDGET_SEC", 0.01),
                patch("premium._CHAT_MEMBER_TIMEOUT_SEC", 0.05),
                patch(
                    "premium._unentitled_candidate_user_ids",
                    return_value=[9001, 9002, 9003],
                ),
                patch("premium.pause_unentitled_subscriptions", pause),
            ):
                n = await prem.expire_unentitled_alerts(bot, db)
            assert n == 0
            pause.assert_not_called()
            # After first ~0.05s timeout, budget 0.01s is exhausted — rest deferred.
            assert bot.get_chat_member.await_count == 1

            # Explicit timeout → skip, not pause (even with large budget).
            prem._FREE_CHAT_CACHE.clear()
            bot2 = MagicMock()
            bot2.get_chat_member = AsyncMock(side_effect=_hang)
            pause2 = MagicMock(side_effect=AssertionError("must not pause on timeout"))
            with (
                patch("premium.FREE_CHAT_ID", -100),
                patch("premium._EXPIRE_UNENTITLED_BUDGET_SEC", 30.0),
                patch("premium._CHAT_MEMBER_TIMEOUT_SEC", 0.02),
                patch(
                    "premium._unentitled_candidate_user_ids",
                    return_value=[9004],
                ),
                patch("premium.pause_unentitled_subscriptions", pause2),
            ):
                assert await prem.expire_unentitled_alerts(bot2, db) == 0
            pause2.assert_not_called()

            # Cache: second call must not hit Telegram.
            prem._FREE_CHAT_CACHE.clear()
            member = MagicMock()
            member.status = "member"
            get_m = AsyncMock(return_value=member)
            bot3 = MagicMock()
            bot3.get_chat_member = get_m
            with patch("premium.FREE_CHAT_ID", -100):
                assert await prem.is_free_chat_member(bot3, 42) is True
                assert await prem.is_free_chat_member(bot3, 42) is True
            assert get_m.await_count == 1

        _asyncio.run(_budget_and_timeout())

        ok3, reason3 = start_trial(db, 50)
        assert not ok3 and reason3 == "used"

        # Background sweep: expire all due trials in one pass.
        db.upsert_user(60)
        db.upsert_user(61)
        db.upsert_user(62)
        s60 = db.add_subscription(
            60, "a", "1", "hi", "dm", 60, None, enabled=True, notify_on_live=True
        )
        s61 = db.add_subscription(
            61, "b", "2", "hi", "dm", 61, None, enabled=True, notify_on_live=True
        )
        future = int(__import__("time").time()) + 86400
        recent = int(__import__("time").time()) - 30
        db.set_premium_trial(60, until_unix=1, used=True)
        db.set_premium_trial(61, until_unix=recent, used=True)
        db.set_premium_trial(62, until_unix=future, used=True)
        expired = prem.expire_due_trials(db)
        assert len(expired) == 2
        by_uid = {uid: until for uid, until in expired}
        assert 60 in by_uid and 61 in by_uid
        assert not prem.trial_expiry_should_notify(by_uid[60], max_age_sec=120)
        assert prem.trial_expiry_should_notify(by_uid[61], max_age_sec=120)
        assert db.get_premium_status(60).trial_until == 0
        assert db.get_premium_status(61).trial_until == 0
        assert db.get_premium_status(62).trial_until == future
        assert db.get_subscription(s60, 60).enabled is False
        assert db.get_subscription(s60, 60).trial_paused is True
        assert db.get_subscription(s61, 61).trial_paused is True
        assert prem.expire_due_trials(db) == []

        db.upsert_user(51)
        apply_lifetime_payment(db, 51, charge_id="life1", stars_paid=2000)
        assert prem.get_status(db, 51).permanent
        db.upsert_user(52)
        apply_features_payment(
            db,
            52,
            feature_ids=["alert_history", "extra_alerts"],
            charge_id="feat1",
            until_unix=10**12,
            stars_paid=40,
        )
        st52 = prem.get_status(db, 52)
        assert st52.feature_active("alert_history")
        assert st52.feature_active("extra_alerts")
        assert not st52.feature_active("twitch_sync")
        assert st52.is_premium
        assert not st52.has_full_plan
        assert st52.feature_charge_id("alert_history") == "feat1"
        assert prem.has_feature_sync(db, 52, "alert_history")
        assert not prem.has_feature_sync(db, 52, "twitch_sync")
        db.clear_premium_feature(52, "alert_history")
        assert not prem.get_status(db, 52).feature_active("alert_history")
        assert prem.get_status(db, 52).feature_active("extra_alerts")

    with tempfile.TemporaryDirectory() as d:
        db = SqliteDatabase(Path(d) / "ref.db")
        db.upsert_user(10)
        db.upsert_user(20)
        assert db.set_referred_by(20, 10) is True
        assert db.set_referred_by(20, 11) is False  # already set
        assert db.get_referred_by(20) == 10
        assert db.set_referred_by(10, 10) is False  # self
        db.set_user_start_arg(20, "referral")
        assert db.get_user_start_arg(20) == "referral"
        db.set_user_start_arg(20, "share")
        assert db.get_user_start_arg(20) == "share"
        assert _start_arg_kind(["site"]) == "website"
        assert _start_arg_kind(["ref_1"]) == "referral"
        assert _start_arg_kind(None) == ""
        assert _start_arg_kind([]) == ""
        apply_stars_payment(
            db, 20, charge_id="pay1", until_unix=10**12, stars_paid=100
        )
        stats = db.get_referral_stats(10)
        assert stats.invited == 1
        assert stats.payments == 1
        assert stats.available_stars == 10
        # Same charge must not double-credit.
        apply_stars_payment(
            db, 20, charge_id="pay1", until_unix=10**12, stars_paid=100
        )
        assert db.get_referral_stats(10).available_stars == 10
        apply_stars_payment(
            db, 20, charge_id="pay2", until_unix=10**12, stars_paid=5000
        )
        assert db.get_referral_stats(10).available_stars == 510
        assert db.request_referral_withdrawal(10, 9999) is None  # over available
        wid = db.request_referral_withdrawal(10, 510)
        assert wid is not None
        assert db.get_referral_stats(10).available_stars == 0
        listed = db.list_referral_withdrawals(10)
        assert len(listed) == 1 and listed[0].id == wid
        pending = db.list_pending_referral_withdrawals()
        assert any(p.id == wid for p in pending)
        paid = db.resolve_referral_withdrawal(wid, "paid")
        assert paid is not None and paid.status == "paid"
        assert db.resolve_referral_withdrawal(wid, "rejected") is None
        assert db.list_pending_referral_withdrawals() == []
        # Alert history: newest first, 60-day storage window.
        assert db.list_alert_history(10) == []
        for i in range(3):
            db.add_alert_history(
                10,
                subscription_id=i + 1,
                twitch_username=f"user{i}",
                alert_type="live" if i % 2 == 0 else "end",
                message_text=f"Hello {i}",
            )
        hist = db.list_alert_history(10)
        assert len(hist) == 3
        assert hist[0].twitch_username == "user2"
        assert hist[0].alert_type == "live"
        assert hist[0].message_text == "Hello 2"
        assert hist[-1].twitch_username == "user0"
        recent = db.list_alert_history(
            10, since=datetime.now(timezone.utc) - timedelta(days=7)
        )
        assert len(recent) == 3
        assert "alert_history" in FEATURE_IDS
        assert "advanced_mode" in FEATURE_IDS
        assert "ignore_keywords" not in FEATURE_IDS
        assert "delay" not in FEATURE_IDS
        assert "repeat" not in FEATURE_IDS
        assert "delete_prev" not in FEATURE_IDS
        assert "pin_message" not in FEATURE_IDS
        assert "custom_buttons" not in FEATURE_IDS
        assert "custom_buttons" in prem.ADVANCED_MODE_FEATURE_IDS
        assert "category_filter" in prem.ADVANCED_MODE_FEATURE_IDS
        assert "pin_message" in prem.ADVANCED_MODE_FEATURE_IDS
        assert "stream_video_preview" in prem.ADVANCED_MODE_FEATURE_IDS
        assert "ai_image" in prem.ADVANCED_MODE_FEATURE_IDS
        assert "schedule_cancel" in prem.ADVANCED_MODE_FEATURE_IDS
        assert "stream_video_preview" not in FEATURE_IDS
        assert "ai_image" not in FEATURE_IDS
        assert "schedule_cancel" not in FEATURE_IDS
        assert tr("premium_feat_advanced_mode", "ru") == "Продвинутые опции оповещений"
        assert tr("premium_feat_ai_image", "ru")
        assert tr("premium_feat_schedule_cancel", "ru")
        assert tr("premium_feat_custom_buttons", "ru")
        assert tr("advanced_options_buttons", "ru")
        assert "⭐" in tr("advanced_options_buttons", "ru")
        from types import SimpleNamespace

        from custom_buttons import (
            chunk_buttons,
            parse_button_from_message,
            parse_button_line,
            dump_custom_buttons,
            parse_custom_buttons,
            styled_inline_button,
        )

        assert parse_button_line("Go | https://example.com") == {
            "text": "Go",
            "url": "https://example.com",
            "style": "",
        }
        assert parse_button_line("Go | https://example.com | Синий") == {
            "text": "Go",
            "url": "https://example.com",
            "style": "primary",
        }
        assert parse_button_line("Go | https://example.com | Зелёный")["style"] == (
            "success"
        )
        assert parse_button_line("Go | https://example.com | Purple") is None
        assert parse_button_line("nope") is None
        dumped = dump_custom_buttons(
            [{"text": "Go", "url": "https://example.com"}, {"text": "x", "url": "bad"}]
        )
        assert len(parse_custom_buttons(dumped)) == 1
        # Demo stream button stores {username}; delivery expands it.
        assert parse_custom_buttons(
            dump_custom_buttons(
                [{"text": "К стриму!", "url": "https://www.twitch.tv/{username}"}]
            )
        )
        # Premium custom emoji in the anchor → icon_custom_emoji_id (Bot API 9.4).
        from custom_buttons import resolve_button_label_and_icon

        emoji_msg = SimpleNamespace(
            text="Clip 😀 | https://example.com",
            entities=[
                SimpleNamespace(
                    type="custom_emoji",
                    offset=5,
                    length=2,  # UTF-16 length of 😀
                    custom_emoji_id="5368324170671202286",
                )
            ],
        )
        parsed_icon = parse_button_from_message(emoji_msg)
        assert parsed_icon is not None
        assert parsed_icon["text"] == "Clip"
        assert parsed_icon["url"] == "https://example.com"
        colored = parse_button_from_message(
            SimpleNamespace(
                text="Clip 😀 | https://example.com | Красный",
                entities=[
                    SimpleNamespace(
                        type="custom_emoji",
                        offset=5,
                        length=2,
                        custom_emoji_id="5368324170671202286",
                    )
                ],
            )
        )
        assert colored is not None
        assert colored["style"] == "danger"
        assert colored["url"] == "https://example.com"
        assert parsed_icon["icon_custom_emoji_id"] == "5368324170671202286"
        assert parsed_icon["icon_fallback"] == "😀"
        dumped_icon = dump_custom_buttons([parsed_icon])
        assert parse_custom_buttons(dumped_icon)[0]["icon_custom_emoji_id"] == (
            "5368324170671202286"
        )
        assert parse_custom_buttons(dumped_icon)[0]["icon_fallback"] == "😀"
        icon_btn = styled_inline_button(
            "Clip",
            url="https://example.com",
            icon_custom_emoji_id="5368324170671202286",
        )
        assert icon_btn.icon_custom_emoji_id == "5368324170671202286"
        # DM/group: Premium icon. Channel/Discord: unicode fallback on the left.
        dm_label, dm_icon = resolve_button_label_and_icon(
            parsed_icon, dest_type="dm"
        )
        assert dm_label == "Clip"
        assert dm_icon == "5368324170671202286"
        ch_label, ch_icon = resolve_button_label_and_icon(
            parsed_icon, dest_type="channel"
        )
        assert ch_label == "😀 Clip"
        assert ch_icon is None
        disc_label, disc_icon = resolve_button_label_and_icon(
            parsed_icon, dest_type="discord"
        )
        assert disc_label == "😀 Clip"
        assert disc_icon is None
        # Regular unicode emoji stay where the user typed them (not custom_emoji entities).
        regular = parse_button_from_message(
            SimpleNamespace(text="Hi 🔥 there | https://example.com", entities=[])
        )
        assert regular is not None
        assert regular["text"] == "Hi 🔥 there"
        assert "icon_custom_emoji_id" not in regular
        only_emoji_msg = SimpleNamespace(
            text="😀 | https://example.com",
            entities=[
                SimpleNamespace(
                    type="custom_emoji",
                    offset=0,
                    length=2,
                    custom_emoji_id="5368324170671202286",
                )
            ],
        )
        only_emoji = parse_button_from_message(only_emoji_msg)
        assert only_emoji is not None
        assert only_emoji["text"] == "😀"
        assert only_emoji["icon_custom_emoji_id"] == "5368324170671202286"
        assert only_emoji["icon_fallback"] == "😀"
        # Several custom emoji → rightmost icon, no leftover abc placeholders.
        multi = SimpleNamespace(
            text="Go 😀😁 | https://example.com",
            entities=[
                SimpleNamespace(
                    type="custom_emoji",
                    offset=3,
                    length=2,
                    custom_emoji_id="111",
                ),
                SimpleNamespace(
                    type="custom_emoji",
                    offset=5,
                    length=2,
                    custom_emoji_id="222",
                ),
            ],
        )
        multi_parsed = parse_button_from_message(multi)
        assert multi_parsed is not None
        assert multi_parsed["text"] == "Go"
        assert multi_parsed["icon_custom_emoji_id"] == "222"
        assert multi_parsed["icon_fallback"] == "😁"
        assert "😀" not in multi_parsed["text"]
        assert "😁" not in multi_parsed["text"]
        assert "{game_description}" in tr("demo_seed_template", "ru")
        assert "{name}" in tr("demo_seed_template", "ru")
        assert tr("demo_seed_stream_btn", "ru") == "К стриму!"
        packed = chunk_buttons(list(range(5)), per_row=2)
        assert packed == [[0, 1], [2, 3], [4]]
        assert chunk_buttons([1], per_row=2) == [[1]]
        assert tr("premium_feat_alert_history", "ru")
        assert "⭐" in tr("advanced_options_ignore", "ru")
        assert tr("advanced_options_premium_only", "ru")
        # Editor shared labels match Extras (same i18n keys).
        from i18n import edit_options_keyboard

        edit_kb = edit_options_keyboard(
            1,
            "ru",
            dest_type="channel",
            delete_previous=False,
            show_advanced=True,
            is_upcoming=False,
        )
        edit_labels = [btn.text for row in edit_kb.inline_keyboard for btn in row]
        for key in (
            "advanced_options_image",
            "advanced_options_strip",
            "advanced_options_ignore",
            "advanced_options_categories",
            "advanced_options_delay",
            "advanced_options_repeat",
            "advanced_options_delete",
            "advanced_options_pin",
        ):
            label = tr(key, "ru")
            assert any(label in text for text in edit_labels), key
        assert tr("advanced_options_chat", "ru") not in "".join(edit_labels)
        assert tr("advanced_options_end_edit", "ru") not in "".join(edit_labels)
        # Shared block order: image → strip → ignore → categories → delay → …
        # (+ preview when template has a link — tested separately below)
        idx = {tr(k, "ru"): None for k in (
            "advanced_options_image",
            "advanced_options_strip",
            "advanced_options_ignore",
            "advanced_options_categories",
            "advanced_options_delay",
            "advanced_options_repeat",
            "advanced_options_delete",
            "advanced_options_pin",
        )}
        for i, text in enumerate(edit_labels):
            for label in idx:
                if label in text and idx[label] is None:
                    idx[label] = i
        order = list(idx.values())
        assert all(v is not None for v in order)
        assert order == sorted(order)
        upcoming_kb = edit_options_keyboard(
            1,
            "ru",
            dest_type="dm",
            show_advanced=True,
            is_upcoming=True,
            show_live_remind=True,
            show_schedule_cancel=True,
            attach_live_remind_button=True,
            notify_on_schedule_cancel=True,
            schedule_reminder_configured=True,
            schedule_reminder_minutes=30,
            schedule_reminder_block_repeats=True,
        )
        upcoming_labels = [btn.text for row in upcoming_kb.inline_keyboard for btn in row]
        assert any(
            tr("advanced_options_live_remind", "ru") in text for text in upcoming_labels
        )
        assert any(
            tr("advanced_options_schedule_block_repeats", "ru") in text
            for text in upcoming_labels
        )
        assert any(
            tr("advanced_options_schedule_cancel", "ru") in text
            for text in upcoming_labels
        )
        assert not any(
            tr("advanced_options_delay", "ru") in text for text in upcoming_labels
        )
        assert tr("advanced_options_preview", "ru")
        assert tr("link_preview_prompt", "ru")
        assert tr("sub_list_schedule_block_repeats_yes", "ru")
        assert tr("alert_live_remind_button", "ru")
        assert tr("schedule_cancel_template_prompt", "ru", placeholders_link="x")
        assert tr("edit_schedule_cancel_prompt", "ru", sub_id=1, current="x", placeholders_link="x")
        assert tr("collab_template_prompt", "ru", placeholders_link="x")
        assert tr(
            "edit_collab_prompt",
            "ru",
            sub_id=1,
            current="x",
            placeholders_link="x",
        )
        assert tr("sub_list_schedule_cancel_yes", "ru")
        assert tr("alert_history_type_schedule_cancel", "ru")
        from handlers.wizard import _sync_adv_preview_conflict
        from unittest.mock import MagicMock

        ctx = MagicMock()
        ctx.user_data = {"adv_want_preview": True, "adv_want_image": True}
        _sync_adv_preview_conflict(ctx)
        assert ctx.user_data["adv_want_preview"] is False
        assert tr("btn_advanced_mode", "ru")  # locale kept; button removed from Settings
        db.upsert_user(77)
        assert db.get_advanced_mode_setting(77) is None
        # Extras checklist is always shown (individual options still Premium-gated).
        assert prem.is_advanced_mode_enabled(db, 77) is True
        db.set_advanced_mode_setting(77, False)
        assert prem.is_advanced_mode_enabled(db, 77) is True
        assert prem.is_advanced_mode_enabled(db, 77, entitled=False) is True
        # Delivery strips advanced options when unentitled; DB row unchanged.
        from twitch import STREAM_VIDEO_PREVIEW_IMAGE_ID

        sid77 = db.add_subscription(
            owner_id=77,
            twitch_username="freeadv",
            twitch_user_id="77",
            message_template="hi",
            dest_type="channel",
            chat_id=-10077,
            thread_id=None,
            delay_minutes=5,
            ignore_keywords="spoiler",
            category_filter='[{"id":"1","name":"X"}]',
            delete_previous=True,
            pin_message=True,
            custom_buttons='[{"text":"t","url":"https://example.com"}]',
            multistream_channels='[{"platform":"youtube","id":"x"}]',
            repeat_notify_minutes="10",
            block_overlap=True,
            notify_on_schedule_cancel=True,
            schedule_cancel_template="canceled",
            image_file_id=STREAM_VIDEO_PREVIEW_IMAGE_ID,
            notify_on_end=True,
            notify_on_live=False,
            end_edit_live_alert=True,
        )
        assert sid77
        raw77 = db.get_subscription(sid77, 77)
        assert raw77 and raw77.delay_minutes == 5
        deliv77 = prem.subscription_for_delivery(db, raw77)
        assert deliv77.delay_minutes == 0
        assert deliv77.ignore_keywords == ""
        assert deliv77.category_filter == ""
        assert deliv77.delete_previous is False
        assert deliv77.pin_message is False
        assert deliv77.custom_buttons == "[]"
        assert deliv77.multistream_channels in ("", "[]")
        assert deliv77.repeat_notify_minutes == ""
        assert deliv77.block_overlap is False
        assert deliv77.notify_on_schedule_cancel is False
        assert deliv77.end_edit_live_alert is False
        assert deliv77.image_file_id is None
        still77 = db.get_subscription(sid77, 77)
        assert still77 and still77.delay_minutes == 5
        assert still77.end_edit_live_alert is True
        assert still77.image_file_id == STREAM_VIDEO_PREVIEW_IMAGE_ID
        # Entitled: delivery keeps stored advanced options.
        db.set_premium_permanent(77, True)
        keep77 = prem.subscription_for_delivery(db, still77)
        assert keep77.delay_minutes == 5
        assert keep77.end_edit_live_alert is True
        assert keep77.pin_message is True
        assert keep77.image_file_id == STREAM_VIDEO_PREVIEW_IMAGE_ID
        db.set_premium_permanent(77, False)
        # Legacy à la carte unlocks still count as advanced_mode entitlement.
        import time as _time

        until = int(_time.time()) + 3600
        db.upsert_user(88)
        db.extend_premium_features(88, ["delay"], until_unix=until, charge_id="c1")
        assert prem.has_feature_sync(db, 88, "advanced_mode")
        assert prem.has_feature_sync(db, 88, "ignore_keywords")
        apply_features_payment(
            db,
            89,
            feature_ids=["advanced_mode"],
            charge_id="c2",
            until_unix=until,
            stars_paid=20,
        )
        assert prem.has_feature_sync(db, 89, "delay")
        assert db.get_advanced_mode_setting(89) is True
        assert prem.is_advanced_mode_enabled(db, 89) is True
        # Demo: Extras still shown; Premium options gated separately.
        import asyncio as _aio
        import demo_mode as _dm
        from unittest.mock import AsyncMock as _AM

        _dm.activate(89)
        assert prem.is_advanced_mode_enabled(db, 89) is True
        _bot = _AM()
        assert (
            _aio.run(prem.advanced_mode_on(_bot, db, 89, channel="other")) is True
        )
        assert (
            _aio.run(prem.advanced_mode_on(_bot, db, 89, channel="marfapr")) is True
        )
        _dm.deactivate(89)
        assert prem.is_advanced_mode_enabled(db, 89) is True
        db.upsert_user(90)
        sid90 = db.add_subscription(
            owner_id=90,
            twitch_username="x",
            twitch_user_id="90",
            message_template="hi",
            dest_type="dm",
            chat_id=90,
            thread_id=None,
            delay_minutes=5,
        )
        assert sid90
        assert prem.is_advanced_mode_enabled(db, 90) is True  # always on
        db.set_premium_permanent(90, True)
        assert prem.is_advanced_mode_enabled(db, 90) is True
        db.set_advanced_mode_setting(90, False)
        assert prem.is_advanced_mode_enabled(db, 90) is True  # setting ignored
        # migrate_advanced_mode_defaults: ON only if entitled + alert options.
        db.upsert_user(91)
        db.set_premium_permanent(91, True)
        sid91 = db.add_subscription(
            owner_id=91,
            twitch_username="y",
            twitch_user_id="91",
            message_template="hi",
            dest_type="dm",
            chat_id=91,
            thread_id=None,
            delay_minutes=3,
        )
        assert sid91
        examined, on_n, off_n = prem.migrate_advanced_mode_defaults(db)
        assert examined >= 1
        assert db.get_advanced_mode_setting(91) is True
        assert db.get_advanced_mode_setting(77) is False  # not entitled
        assert db.is_message_draft_enabled(77) is True  # default on
        db.set_message_draft_enabled(77, False)
        assert db.is_message_draft_enabled(77) is False
        db.set_message_draft_enabled(77, True)
        assert db.is_message_draft_enabled(77) is True
        assert on_n >= 1 and off_n >= 1
        assert tr("btn_alert_history_more", "ru") == "Ещё"
        assert tr("alert_history_go_stream", "ru") == "Перейти к стриму"
        assert "<b>📅 " in tr("alert_history_day", "ru", date="пятница, 14 августа")
        assert _format_vod_timestamp(45) == "45s"
        assert _format_vod_timestamp(125) == "2m5s"
        assert _format_vod_timestamp(3723) == "1h2m3s"
        assert _twitch_vod_url("99") == "https://www.twitch.tv/videos/99"
        assert _twitch_vod_url("99", 125) == "https://www.twitch.tv/videos/99?t=2m5s"
        assert _vod_id_from_videos([{"id": "v1", "stream_id": "s1"}], "s1") == "v1"
        assert _vod_id_from_videos([{"id": "v1", "stream_id": "s1"}], "no") == ""
        vod_text = _format_watch_vod_suggestions(
            [
                {
                    "id": "99",
                    "user_login": "alice",
                    "user_name": "Alice",
                    "title": "Hi",
                    "game_name": "Just Chatting",
                    "duration": "1h2m3s",
                    "url": "https://www.twitch.tv/videos/99",
                }
            ],
            WatchPrefs(
                categories=[{"id": "1", "name": "Just Chatting"}],
                min_viewers=0,
                max_viewers=None,
                language=None,
                tags=[],
                exclude_mature=False,
            ),
            "en",
        )
        assert "No one is live" in vod_text
        assert "https://www.twitch.tv/videos/99" in vod_text
        assert 'href="https://www.twitch.tv/alice"' in vod_text
        assert "@alice" not in vod_text
        assert "1h2m3s" in vod_text
        # Without video id — skip item (never fall back to channel URL).
        no_id = _format_watch_vod_suggestions(
            [
                {
                    "id": "",
                    "user_login": "alice",
                    "user_name": "Alice",
                    "title": "Hi",
                    "game_name": "Just Chatting",
                    "duration": "1h",
                    "url": "https://www.twitch.tv/alice",
                }
            ],
            WatchPrefs(
                categories=[{"id": "1", "name": "Just Chatting"}],
                min_viewers=0,
                max_viewers=None,
                language=None,
                tags=[],
                exclude_mature=False,
            ),
            "en",
        )
        assert "alice" not in no_id
        assert "twitch.tv/alice" not in no_id
        cat_item = AlertHistoryEntry(
            id=1,
            owner_id=1,
            subscription_id=1,
            twitch_username="frank_sg",
            alert_type="category",
            message_text="",
            sent_at="",
            vod_id="99",
            vod_offset_seconds=125,
        )
        assert _alert_history_item_url(cat_item) == "https://www.twitch.tv/videos/99?t=2m5s"
        live_item = AlertHistoryEntry(
            id=1,
            owner_id=1,
            subscription_id=1,
            twitch_username="frank_sg",
            alert_type="live",
            message_text="",
            sent_at="",
            vod_id="99",
            vod_offset_seconds=125,
        )
        assert _alert_history_item_url(live_item) == "https://www.twitch.tv/videos/99"
        hist_block = _format_alert_history_block(
            time_str="17:00",
            username="frank_sg",
            body="Hello <b>x</b>",
            lang="ru",
        )
        assert "• 17:00 — <b>frank_sg</b> 🙄" in hist_block
        # Stored alert bodies are already Telegram HTML — do not escape again.
        assert "Hello <b>x</b>" in hist_block
        assert "&lt;b&gt;" not in hist_block
        assert '<a href="https://twitch.tv/frank_sg">Перейти к стриму</a>' in hist_block
        viewed_block = _format_alert_history_block(
            time_str="17:00",
            username="frank_sg",
            body="Hi",
            lang="ru",
            viewed=True,
            history_id=42,
            bot_username="test_bot",
        )
        assert "🫣" in viewed_block
        assert "Не просмотрено" in viewed_block
        assert "start=ah_u_42" in viewed_block
        assert "start=ah_vb_42" in viewed_block
        unseen_block = _format_alert_history_block(
            time_str="17:00",
            username="frank_sg",
            body="Hi",
            lang="ru",
            viewed=False,
            history_id=7,
            bot_username="test_bot",
        )
        assert "🙄" in unseen_block
        assert "Просмотрено" in unseen_block
        assert "start=ah_v_7" in unseen_block
        assert "videos/99?t=2m5s" in _format_alert_history_block(
            time_str="17:00",
            username="frank_sg",
            body="Hi",
            lang="ru",
            stream_url="https://www.twitch.tv/videos/99?t=2m5s",
        )
        db.add_alert_history(
            11,
            subscription_id=1,
            twitch_username="a",
            alert_type="live",
            message_text="1",
        )
        db.add_alert_history(
            11,
            subscription_id=1,
            twitch_username="b",
            alert_type="live",
            message_text="2",
        )
        db.add_alert_history(
            11,
            subscription_id=1,
            twitch_username="c",
            alert_type="live",
            message_text="3",
        )
        rows11 = db.list_alert_history(11)
        assert all(not r.viewed for r in rows11)
        mid_id = rows11[1].id
        assert db.set_alert_history_viewed(11, mid_id, viewed=True)
        assert db.list_alert_history(11)[1].viewed is True
        n_below = db.set_alert_history_viewed_below(11, mid_id, viewed=True)
        assert n_below >= 2
        after_below = {r.id: r.viewed for r in db.list_alert_history(11)}
        assert after_below[mid_id] is True
        assert after_below[rows11[2].id] is True
        assert after_below[rows11[0].id] is False
        assert db.set_alert_history_viewed(11, mid_id, viewed=False)
        assert db.list_alert_history(11)[1].viewed is False
        assert tr("alert_history_mark_viewed", "ru") == "Просмотрено"
        assert tr("alert_history_mark_unviewed", "ru") == "Не просмотрено"
        assert tr("alert_history_mark_viewed_below", "ru") == "Просмотрено всё ниже"
        nav_mid = _alert_history_nav_keyboard("ru", 0, 3, show_more=True)
        assert nav_mid is not None
        mid_data = [b.callback_data for row in nav_mid.inline_keyboard for b in row]
        assert "alert_history:page:1" in mid_data
        assert "alert_history:more" not in mid_data
        nav_last = _alert_history_nav_keyboard("ru", 2, 3, show_more=True)
        last_data = [b.callback_data for row in nav_last.inline_keyboard for b in row]
        assert "alert_history:more" in last_data
        assert "alert_history:page:1" in last_data
        nav_free_one = _alert_history_nav_keyboard("ru", 0, 1, show_more=True)
        assert nav_free_one is not None
        assert any(
            b.callback_data == "alert_history:more"
            for row in nav_free_one.inline_keyboard
            for b in row
        )
        nav_premium_one = _alert_history_nav_keyboard("ru", 0, 1, show_more=False)
        assert nav_premium_one is not None
        assert any(
            b.callback_data == "alert_history:menu"
            for row in nav_premium_one.inline_keyboard
            for b in row
        )
        # Newest-first, same order as list_alert_history (id DESC).
        fat_items = [
            AlertHistoryEntry(
                id=i,
                owner_id=10,
                subscription_id=1,
                twitch_username=f"u{i}",
                alert_type="live",
                message_text=("x" * 800),
                sent_at=datetime.now(timezone.utc).isoformat(),
                viewed=(i != 0 and i != 11),
            )
            for i in range(11, -1, -1)
        ]
        pages, unwatched = _build_alert_history_chunks(fat_items, "ru", 7)
        assert len(pages) > 1
        assert all(len(p) <= 4100 for p in pages)
        # Jump to oldest unviewed (u0), not newest (u11).
        assert unwatched == len(pages) - 1
        assert "u0" in pages[unwatched]
        assert "u11" in pages[0]
        db.add_alert_history(
            10,
            subscription_id=9,
            twitch_username="frank_sg",
            alert_type="category",
            message_text="cat",
            twitch_user_id="uid1",
            stream_id="sid1",
            vod_offset_seconds=125,
        )
        vod_row = db.list_alert_history(10)[0]
        assert vod_row.stream_id == "sid1"
        assert vod_row.twitch_user_id == "uid1"
        assert vod_row.vod_offset_seconds == 125
        db.set_alert_history_vod_id(vod_row.id, "99")
        assert db.list_alert_history(10)[0].vod_id == "99"
        # Reject restores available balance.
        apply_stars_payment(
            db, 20, charge_id="pay3", until_unix=10**12, stars_paid=1000
        )
        wid2 = db.request_referral_withdrawal(10, 100)
        assert wid2 is not None
        assert db.get_referral_stats(10).available_stars == 0
        rejected = db.resolve_referral_withdrawal(wid2, "rejected")
        assert rejected is not None and rejected.status == "rejected"
        assert db.get_referral_stats(10).available_stars == 100
        trials = db.list_active_trial_users()
        trial_list = "".join(
            tr(
                "weekly_trial_line",
                "ru",
                user_id=user_id,
                until=datetime.fromtimestamp(until, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M UTC"
                ),
            )
            for user_id, until in trials
        )
        assert tr(
            "weekly_new_users",
            "ru",
            users=100,
            users_delta=" (+41)",
            count=1,
            paid=2,
            trials=len(trials),
            trial_list=trial_list,
            trials_delta=" (0)",
        )
        assert tr(
            "monthly_new_users",
            "en",
            period="August 2026",
            users=500,
            users_delta="",
            count=10,
            paid=3,
            trials=0,
            trial_list="",
            trials_delta="",
        ).startswith("📊 Stats for August 2026")
        from handlers.monitoring import (
            _delta_suffix,
            _format_growth_report,
            _load_admin_growth_snapshots,
            _normalize_growth_snapshot_row,
            _previous_calendar_month_bounds,
            _save_admin_growth_snapshot,
        )

        assert _delta_suffix(5, None) == ""
        assert _delta_suffix(5, 3) == " (+2)"
        assert _delta_suffix(2, 5) == " (-3)"
        assert _delta_suffix(4, 4) == " (0)"
        assert _normalize_growth_snapshot_row(
            {"users": 200, "trials": 3}
        ) == {"users": 200, "trials": 3}
        assert _normalize_growth_snapshot_row(
            {"count": 10, "paid": 2, "trials": 1}
        ) == {"trials": 1}
        assert _normalize_growth_snapshot_row({"trials": 1}) is None
        snap_path = Path(tempfile.mkdtemp()) / "admin_growth_snapshots.json"
        snap_path.write_text(
            json.dumps(
                {
                    "weekly": {"count": 5, "paid": 1, "trials": 2},
                    "monthly": {"users": 90, "trials": 4},
                }
            ),
            encoding="utf-8",
        )
        loaded = _load_admin_growth_snapshots(snap_path)
        assert loaded["weekly"] == {"trials": 2}
        assert loaded["monthly"] == {"users": 90, "trials": 4}
        _save_admin_growth_snapshot(
            "weekly", users=233, trials=0, path=snap_path
        )
        raw_after = json.loads(snap_path.read_text(encoding="utf-8"))
        assert raw_after["weekly"] == {"users": 233, "trials": 0}
        assert raw_after["monthly"] == {"users": 90, "trials": 4}
        start, end = _previous_calendar_month_bounds(
            datetime(2026, 9, 1, 10, 0, tzinfo=timezone(timedelta(hours=3)))
        )
        assert start.year == 2026 and start.month == 8 and start.day == 1
        assert end.year == 2026 and end.month == 9 and end.day == 1
        growth = _format_growth_report(
            "ru",
            template_key="weekly_new_users",
            users=1041,
            count=5,
            paid=1,
            trials=[],
            previous={"users": 1000, "trials": 0},
        )
        assert "Всего пользователей: 1041 (+41)" in growth
        assert "Новых за неделю: 5" in growth
        assert "Платных (Stars) за неделю: 1" in growth
        assert db.count_new_users_between(
            datetime.now(timezone.utc) - timedelta(days=1),
            datetime.now(timezone.utc) + timedelta(days=1),
        ) >= 0
        assert "настройках" in tr("broadcast_footer", "ru", type="x")
        assert "Settings" in tr("broadcast_footer", "en", type="x")
        mon = Path("handlers/monitoring.py").read_text(encoding="utf-8")
        assert mon.count("dm_main_menu_keyboard(") >= 3
        sett = Path("handlers/settings.py").read_text(encoding="utf-8")
        assert "dm_main_menu_keyboard(" in sett.split(
            "async def announce_new_beta_features", 1
        )[1].split("async def ", 1)[0]
        assert tr("broadcast_type_other", "ru") == "📢 Прочие"
        assert tr("broadcast_type_other", "en") == "📢 Other"
        assert tr("broadcast_type_max", "ru") == "📱 Отправка в Max"
        assert tr("broadcast_type_max", "en") == "📱 Send to Max"
        assert tr("broadcast_pin", "ru") == "Закреп"
        assert tr("broadcast_pin", "en") == "Pin"
        assert tr("schedule_pick_month", "ru")
        assert tr("schedule_pick_day", "en", month="Sep")
        from i18n import schedule_keyboard, schedule_month_keyboard

        sched_cbs = {
            (btn.callback_data or "")
            for row in schedule_keyboard("ru", {"date_page": 0, "date_offset": 0}).inline_keyboard
            for btn in row
        }
        assert "sched:calendar" in sched_cbs
        month_cbs = {
            (btn.callback_data or "")
            for row in schedule_month_keyboard("ru").inline_keyboard
            for btn in row
        }
        assert any(c.startswith("sched:month:") for c in month_cbs)
        assert "sched:time" in month_cbs
        assert "Partner" in tr("btn_partner", "en") or "🤝" in tr("btn_partner", "en")

    status_ok = {
        "status": {"indicator": "none", "description": "All Systems Operational"},
        "components": [
            {"name": "Chat", "status": "operational", "group": False},
            {"name": "Login", "status": "operational", "group": False},
            {"name": "Group", "status": "major_outage", "group": True},
        ],
        "incidents": [],
    }
    status_bad = {
        "status": {"indicator": "major", "description": "Partial System Outage"},
        "components": [
            {"name": "Chat", "status": "partial_outage", "group": False},
            {"name": "Login", "status": "operational", "group": False},
        ],
        "incidents": [
            {"id": "abc", "name": "Chat issues", "status": "investigating"},
        ],
    }
    fp_ok = twitch_status_fingerprint(status_ok)
    fp_bad = twitch_status_fingerprint(status_bad)
    assert fp_ok[0] == "none"
    assert ("Chat", "operational") in fp_ok[1]
    assert all(name != "Group" for name, _ in fp_ok[1])
    assert fp_ok != fp_bad
    assert fp_bad[0] == "major"
    assert ("abc", "investigating") in fp_bad[2]
    from handlers.monitoring import (
        CURSOR_STATUS_HOST,
        _cursor_fingerprint_unhealthy,
        _should_notify_status_change,
        _statuspage_fingerprint_unhealthy,
    )

    assert not _statuspage_fingerprint_unhealthy(fp_ok, ok_indicator="none")
    assert _statuspage_fingerprint_unhealthy(fp_bad, ok_indicator="none")
    # Outage always notifies; recovery only after an outage DM.
    assert _should_notify_status_change(unhealthy=True, alerted_down=False)
    assert _should_notify_status_change(unhealthy=True, alerted_down=True)
    assert _should_notify_status_change(unhealthy=False, alerted_down=True)
    assert not _should_notify_status_change(unhealthy=False, alerted_down=False)
    assert not _cursor_fingerprint_unhealthy(("none", "All Systems Operational"))
    assert _cursor_fingerprint_unhealthy(("major", "Partial Outage"))
    msg_ru = _format_twitch_status_message("ru", status_bad)
    assert "Twitch Status" in msg_ru
    assert "Chat" in msg_ru
    assert "настройках" in msg_ru
    status_host = urlparse(TWITCH_STATUS_PAGE_URL).hostname
    assert status_host is not None
    assert any(
        urlparse(href).hostname == status_host
        for href in re.findall(r'href="([^"]+)"', msg_ru)
    )
    msg_ok = _format_twitch_status_message("en", status_ok)
    assert "All Systems Operational" in msg_ok
    assert "Settings" in msg_ok
    assert tr("broadcast_started", "ru")
    menu_ru = tr("sys_notifications_menu", "ru")
    assert f"({TWITCH_STATUS_HOST})" in menu_ru
    # Parse parenthetical hosts — not a URL substring sanitization check (CodeQL).
    menu_hosts = set(re.findall(r"\(([a-z0-9.-]+)(?:;|\))", menu_ru))
    assert CURSOR_STATUS_HOST not in menu_hosts
    admin_menu_ru = tr("sys_notifications_menu_admin", "ru")
    assert f"({TWITCH_STATUS_HOST})" in admin_menu_ru
    admin_menu_hosts = set(
        re.findall(r"\(([a-z0-9.-]+)(?:;|\))", admin_menu_ru)
    )
    assert CURSOR_STATUS_HOST in admin_menu_hosts
    assert "Twitch" in tr("sys_availability_label", "ru")
    assert "Cursor" not in tr("sys_availability_label", "ru")
    assert "Cursor" not in tr("broadcast_type_availability", "ru")
    assert tr("sys_beta_label", "ru")
    assert tr("beta_announce_header", "ru")
    assert tr("drops_configure_locked", "ru")

    from handlers.monitoring import _format_cursor_status_message

    cursor_msg = _format_cursor_status_message(
        "en",
        {"status": {"indicator": "major", "description": "Partial Outage"}},
    )
    assert "Cursor Status" in cursor_msg
    assert "Settings" in cursor_msg
    mon_src = Path("handlers/monitoring.py").read_text(encoding="utf-8")
    # Cursor: admins ∩ availability recipients (no beta audience).
    assert mon_src.count("if uid in avail") == 1
    assert "user_ids_with_active_enrollment" not in mon_src
    assert "check_posthog_status" not in mon_src
    assert "check_polylane_status" not in mon_src
    assert "poll_polylane_new_issues" not in mon_src
    assert "notify_admins_polylane_issue" not in mon_src

    def _fake_sub(**kwargs):
        base = dict(
            notify_on_category_change=False,
            notify_on_end=False,
            schedule_reminder_minutes=0,
            notify_on_live=True,
        )
        base.update(kwargs)
        return type("Sub", (), base)()

    assert _edit_present_types([_fake_sub()]) == ["live"]
    assert _edit_present_types(
        [
            _fake_sub(notify_on_end=True, notify_on_live=False),
            _fake_sub(notify_on_category_change=True, notify_on_live=False),
            _fake_sub(),
        ]
    ) == ["live", "category", "end"]
    assert _edit_present_types(
        [
            _fake_sub(giveaway_watch_prefs='{"igdb_game_id":1,"game_name":"X"}'),
            _fake_sub(),
        ]
    ) == ["live", "giveaway_watch"]

    import beta as beta_mod
    from premium import ensure_trial_expired, has_feature_sync

    beta_mod._self_check()
    with tempfile.TemporaryDirectory() as beta_tmp:
        manifest = Path(beta_tmp) / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "features": [
                        {
                            "id": "sc_premium_beta",
                            "branch": "feat/sc-premium-beta",
                            "title_key": "beta_feat_sc",
                            "description_key": "beta_feat_sc_desc",
                            "issue_label": "beta/sc-premium-beta",
                            "stage": "beta",
                            "premium_feature_id": "schedule_publish",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        beta_mod.load_manifest(manifest)
        bdb = SqliteDatabase(Path(beta_tmp) / "beta.db")
        bdb.upsert_user(99)
        ensure_trial_expired(bdb, 99)
        assert not has_feature_sync(bdb, 99, "schedule_publish")
        bdb.set_beta_enrollment(99, "sc_premium_beta", True)
        assert has_feature_sync(bdb, 99, "schedule_publish")
        assert beta_mod.enrollment_counts(bdb, 99) == (1, 1)
        beta_mod.load_manifest(beta_mod.manifest_path())

    from i18n import beta_mode_btn, is_menu_button

    pause_ids = {f.id for f in beta_mod.list_features()}
    assert "pause-notifications" not in pause_ids
    pause_feat = beta_mod.get_feature("pause-notifications")
    assert pause_feat is not None and pause_feat.stage == "ga"
    assert btn("pause_notifications", "ru") == "⏸ Пауза оповещений"
    assert btn("pause_notifications", "en") == "⏸ Pause alerts"
    assert "0 дней" in tr("pause_notifications_prompt", "ru")
    assert "0 days" in tr("pause_notifications_prompt", "en")
    assert is_menu_button(btn("pause_notifications", "ru"))
    # Sticky rename aliases: covered by checks_flow_nav._check_menu_button_sticky_aliases.
    with tempfile.TemporaryDirectory() as pause_tmp:
        pdb = SqliteDatabase(Path(pause_tmp) / "pause.db")
        pdb.upsert_user(501)
        assert not _user_notifications_paused(pdb, 501)
        until = int((datetime.now(timezone.utc) + timedelta(days=2)).timestamp())
        pdb.set_notifications_paused_until(501, until)
        assert _user_notifications_paused(pdb, 501)
        pdb.set_notifications_paused_until(501, 0)
        assert not _user_notifications_paused(pdb, 501)
        expired = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp())
        pdb.set_notifications_paused_until(501, expired)
        assert not _user_notifications_paused(pdb, 501)
    until_label = _format_pause_until(
        int(datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc).timestamp()), "ru"
    )
    assert "2026" in until_label

    assert btn("beta_mode", "ru") == "🧪 Бета"
    assert btn("beta_mode", "en") == "🧪 Beta"

    assert beta_mode_btn("ru", 0, 0) == "🧪 Бета (0/0)"
    assert beta_mode_btn("en", 1, 3) == "🧪 Beta (1/3)"
    assert is_menu_button(beta_mode_btn("ru", 2, 5))
    assert not is_menu_button("not a menu button")

    assert "stream_chat" not in FEATURE_IDS
    assert "follow_monitor" in FEATURE_IDS
    assert "follow_monitor" in prem.purchasable_feature_ids()
    assert "ai_clips" in FEATURE_IDS
    assert "ai_clips" in prem.purchasable_feature_ids()
    assert "channel_stats" in FEATURE_IDS
    assert "channel_stats" in prem.purchasable_feature_ids()
    assert not prem.premium_feature_in_unreleased_beta("follow_monitor")
    assert not prem.premium_feature_in_unreleased_beta("ai_clips")
    assert not prem.premium_feature_in_unreleased_beta("channel_stats")
    assert tr("premium_feat_channel_stats", "ru")
    assert tr("premium_feat_channel_stats_desc", "en")
    assert tr("btn_channel_stats", "ru")
    assert "vod_proxy" in FEATURE_IDS
    assert "vod_proxy" in prem.purchasable_feature_ids()
    assert not prem.premium_feature_in_unreleased_beta("vod_proxy")
    assert tr("premium_feat_vod_proxy", "ru")
    assert tr("premium_feat_vod_proxy_desc", "en")
    assert tr("btn_vod_proxy", "ru")
    assert "24" in tr("vod_proxy_prompt", "ru")
    from handlers.channel_stats import (
        FEATURE_ID as _CS_FID,
        aggregate_samples,
        build_snapshot,
        SAMPLE_INTERVAL_SEC,
    )
    from db.models import ChannelStatsSample as _CSS
    from db.models import ChannelStatsTrack as _CST

    assert _CS_FID == "channel_stats"
    assert SAMPLE_INTERVAL_SEC == 600
    from pathlib import Path as _CsPath

    _cs_src = (_CsPath(__file__).resolve().parents[1] / "handlers" / "channel_stats.py").read_text(
        encoding="utf-8"
    )
    # Identity OAuth must not fan-out empty-scope refresh (would wipe full scopes).
    assert "apply_oauth_success_tokens" not in _cs_src
    assert "channel_stats_cold_start" not in _cs_src.split(
        "def render_channel_stats_card", 1
    )[1].split("async def _send_oauth_prompt", 1)[0]
    assert "{channel_link}" in tr("channel_stats_caption", "ru")
    assert "twitch_login_link_html" in _cs_src
    assert "<b>" not in tr("channel_stats_caption", "ru")
    assert "<b>" not in tr("channel_stats_caption", "en")
    _cs_base = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)
    _cs_samples = [
        _CSS(
            i + 1,
            1,
            (_cs_base + timedelta(hours=i)).isoformat(),
            3,
            "g",
            "Fallout",
            "s",
        )
        for i in range(8)
    ]
    _cs_weeks, _cs_games, _cs_peak = aggregate_samples(
        _cs_samples, now=_cs_base + timedelta(days=1)
    )
    assert _cs_peak == 3
    assert _cs_games.get("Fallout", 0) > 0
    _cs_snap = build_snapshot(
        track=_CST(1, True, "1", "u", "U", None, None),
        samples=_cs_samples,
        tt={},
        now=_cs_base + timedelta(days=1),
    )
    assert not _cs_snap.cold_start
    assert _cs_snap.sample_count == 8
    # Games section covers the same last-4-weeks window as the KPIs:
    # a game played only 6 weeks ago must not crowd out recent categories.
    _cs_old = [
        _CSS(
            100 + i,
            1,
            (_cs_base - timedelta(weeks=6, hours=i)).isoformat(),
            3,
            "old",
            "OldGame",
            "s",
        )
        for i in range(8)
    ]
    _cs_snap_old = build_snapshot(
        track=_CST(1, True, "1", "u", "U", None, None),
        samples=_cs_samples + _cs_old,
        tt={},
        now=_cs_base + timedelta(days=1),
    )
    _cs_game_names = [g for g, _h in _cs_snap_old.games]
    assert "Fallout" in _cs_game_names
    assert "OldGame" not in _cs_game_names
    with tempfile.TemporaryDirectory() as _csd:
        _csdb = SqliteDatabase(Path(_csd) / "cs.db")
        _csdb.upsert_user(41)
        _csdb.upsert_channel_stats_track(
            41,
            enabled=True,
            twitch_user_id="41",
            twitch_login="cstat",
            display_name="C",
            linked_at=_cs_base.isoformat(),
        )
        assert _csdb.has_any_enabled_channel_stats()
        _csdb.set_channel_stats_track_enabled(41, False)
        assert not _csdb.has_any_enabled_channel_stats()
        # Pause keeps row (settings preserved).
        assert _csdb.get_channel_stats_track(41) is not None
    fm_feat = beta_mod.get_feature("follow-monitor")
    assert fm_feat is not None and fm_feat.premium_feature_id == "follow_monitor"
    assert fm_feat.stage == "ga"
    ai_feat = beta_mod.get_feature("ai-clips")
    assert ai_feat is not None and ai_feat.premium_feature_id == "ai_clips"
    assert ai_feat.stage == "ga"
    assert tr("premium_feat_ai_clips", "ru")
    assert tr("premium_feat_ai_clips_desc", "ru")
    assert tr("premium_feat_follow_monitor", "ru")
    assert tr("beta_feat_follow_monitor", "en")
    from handlers.follow_monitor import _sync_owner_blocking

    with tempfile.TemporaryDirectory() as _fmd:
        fmdb = SqliteDatabase(Path(_fmd) / "fm.db")
        fmdb.upsert_user(31)
        _now = datetime.now(timezone.utc).isoformat()
        fmdb.upsert_follow_monitor(
            31,
            enabled=True,
            twitch_user_id="b",
            twitch_login="b",
            refresh_token="r",
            next_sync_at=_now,
            baseline_done=False,
        )

        class _FakeFollowTwitch:
            def __init__(self) -> None:
                self.rows: list[dict] = [
                    {
                        "user_id": "1",
                        "user_login": "a",
                        "user_name": "A",
                        "followed_at": _now,
                    },
                    {
                        "user_id": "2",
                        "user_login": "b",
                        "user_name": "B",
                        "followed_at": _now,
                    },
                ]

            def refresh_user_token(self, rt: str) -> dict:
                return {"access_token": "a", "refresh_token": rt or "r"}

            def token_has_scope(self, access: str, scope: str) -> bool:
                return True

            def get_channel_followers(self, access: str, bid: str) -> list:
                return self.rows

        _ftw = _FakeFollowTwitch()
        _mon = fmdb.get_follow_monitor(31)
        events, ok = _sync_owner_blocking(fmdb, _ftw, _mon)
        assert ok and events == []
        assert fmdb.count_follow_monitor_followers(31) == 2
        assert fmdb.count_follow_monitor_events(31) == 0
        _mon = fmdb.get_follow_monitor(31)
        assert _mon and _mon.baseline_done
        _ftw.rows = [
            {
                "user_id": "2",
                "user_login": "b",
                "user_name": "B",
                "followed_at": _now,
            },
            {
                "user_id": "3",
                "user_login": "c",
                "user_name": "C",
                "followed_at": _now,
            },
        ]
        events, ok = _sync_owner_blocking(fmdb, _ftw, _mon)
        assert ok
        assert sum(1 for e in events if e[0] == "follow") == 1
        assert sum(1 for e in events if e[0] == "unfollow") == 1
        assert fmdb.count_follow_monitor_events(31, event_type="follow") == 1
        assert fmdb.count_follow_monitor_events(31, event_type="unfollow") == 1
        from handlers.follow_monitor import _build_digest_text

        digest = _build_digest_text(
            "ru", events, notify_follow=True, notify_unfollow=True
        )
        assert digest is not None
        assert 'href="https://www.twitch.tv/c"' in digest
        assert "@c" not in digest.lower()
        assert _build_digest_text(
            "ru", events, notify_follow=False, notify_unfollow=False
        ) is None
        from handlers.follow_monitor import (
            _LIST_KIND_CURRENT,
            _LIST_KIND_NEW,
            _LIST_KIND_NEW_UNFOLLOW,
            _LIST_KIND_UNFOLLOW,
            _format_event_date,
            _format_follower_line,
            _load_list_pages,
            _new_list_since_iso,
        )
        from i18n import follow_monitor_keyboard as fm_kb

        assert any(
            (b.callback_data or "") == "follow_monitor:list:new_unfollow"
            for row in fm_kb("ru", enabled=True).inline_keyboard
            for b in row
        )
        kb_on = fm_kb("ru", enabled=True, notify_live=True)
        live_row = kb_on.inline_keyboard[1]
        assert live_row[0].callback_data == "follow_monitor:notify:live"
        assert "Live оповещения" in (live_row[0].text or "")
        assert "✅" in (live_row[0].text or "")
        kb_off = fm_kb("ru", enabled=False)
        assert not any(
            (b.callback_data or "") == "follow_monitor:notify:live"
            for row in kb_off.inline_keyboard
            for b in row
        )
        assert tr("follow_monitor_notify_live", "ru") == "Live оповещения"
        assert tr("follow_monitor_notify_live", "en")
        assert tr("follow_monitor_btn_list_new_unfollow", "ru")
        old_iso = (
            datetime.now(timezone.utc) - timedelta(days=45)
        ).isoformat()
        recent_iso = datetime.now(timezone.utc).isoformat()
        fmdb.add_follow_monitor_events(
            31,
            [("follow", "9", "oldie", "Oldie")],
            detected_at=old_iso,
        )
        fmdb.add_follow_monitor_events(
            31,
            [("unfollow", "8", "gone", "Gone")],
            detected_at=recent_iso,
        )
        assert fmdb.count_follow_monitor_events(
            31, event_type="follow", since=_new_list_since_iso()
        ) == 1
        assert fmdb.count_follow_monitor_events(31, event_type="follow") == 2
        new_pages = _load_list_pages(fmdb, 31, "ru", _LIST_KIND_NEW)
        assert new_pages
        assert "oldie" not in "\n".join(new_pages).lower()
        assert "c" in "\n".join(new_pages).lower()
        unf_pages = _load_list_pages(fmdb, 31, "ru", _LIST_KIND_NEW_UNFOLLOW)
        assert unf_pages
        assert "gone" in "\n".join(unf_pages).lower()
        assert _format_event_date(recent_iso) in "\n".join(unf_pages)
        assert "—" in _format_follower_line("x", "X", at=recent_iso)
        cur_pages = _load_list_pages(fmdb, 31, "ru", _LIST_KIND_CURRENT)
        assert cur_pages
        cur_text = "\n".join(cur_pages)
        assert "c" in cur_text.lower()
        assert _format_event_date(_now) in cur_text
        all_unf = _load_list_pages(fmdb, 31, "ru", _LIST_KIND_UNFOLLOW)
        assert all_unf
        all_unf_text = "\n".join(all_unf)
        assert "gone" in all_unf_text.lower()
        assert _format_event_date(recent_iso) in all_unf_text
        import asyncio as _fm_asyncio
        from types import SimpleNamespace
        from handlers.follow_monitor import notify_follow_monitor_live

        fmdb.set_premium_permanent(31, True)
        fmdb.set_user_locale(31, "ru")
        fmdb.set_follow_monitor_notify(31, notify_live=True)
        fmdb.set_follow_monitor_eventsub_id(31, "es-live")
        sent: list[str] = []

        class _LiveTwitch:
            def __init__(self, live: bool) -> None:
                self.live = live

            def get_live_streams(self, user_ids, **_kw):
                if not self.live:
                    return {}
                return {uid: {"user_id": uid} for uid in user_ids}

        class _LiveBot:
            async def send_message(self, chat_id, text, **_kw):
                sent.append(text)

        live_app = SimpleNamespace(
            bot_data={"db": fmdb, "twitch": _LiveTwitch(False)},
            bot=_LiveBot(),
        )
        ev = SimpleNamespace(
            subscription_id="es-live",
            broadcaster_user_id="b",
            user_id="77",
            user_login="raidfan",
            user_name="RaidFan",
            followed_at=_now,
        )
        _fm_asyncio.run(notify_follow_monitor_live(live_app, ev))
        assert sent == []
        assert not fmdb.follow_monitor_has_follower(31, "77")
        live_app.bot_data["twitch"] = _LiveTwitch(True)
        _fm_asyncio.run(notify_follow_monitor_live(live_app, ev))
        assert sent and "raidfan" in sent[0].lower()
        assert fmdb.follow_monitor_has_follower(31, "77")
        sent.clear()
        _fm_asyncio.run(notify_follow_monitor_live(live_app, ev))
        assert sent == []
    # Schedule publish/vacation must not kick Follow/Unfollow sync early.
    _sched_src = (
        Path(__file__).resolve().parents[1] / "handlers" / "stream_schedule.py"
    ).read_text(encoding="utf-8")
    assert _sched_src.count("sync_follow_monitor=False") >= 2
    assert "stream-chat" not in {f.id for f in beta_mod.list_features()}
    assert "deleted-subscriptions-cart" not in {f.id for f in beta_mod.list_features()}
    sc_feat = beta_mod.get_feature("stream-chat")
    assert sc_feat is not None and not sc_feat.premium_feature_id
    assert sc_feat.stage == "ga"
    assert "stream_chat" not in prem.purchasable_feature_ids()
    assert "deleted_subscriptions_cart" in prem.purchasable_feature_ids()
    assert tr("menu_btn_chat", "ru") == "Чат"
    assert tr("beta_feat_stream_chat", "en")
    from chat_webapp import (
        WEBAPP_DIR,
        chat_webapp_url,
        make_webapp_token,
        parse_webapp_token,
        static_file,
        validate_webapp_init_data,
        validate_webapp_token,
    )
    from premium import chat_daily_send_limit

    assert (WEBAPP_DIR / "index.html").is_file()
    assert static_file("index.html") is not None
    assert static_file("app.js") is not None
    assert '/app/chat/app.js?v=22' in (WEBAPP_DIR / "index.html").read_text(
        encoding="utf-8"
    )
    assert 'startsWith("unauthorized")' in (WEBAPP_DIR / "app.js").read_text(
        encoding="utf-8"
    )
    html = (WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-twitch"' not in html
    assert 'id="btn-info"' not in html
    assert 'id="info-panel"' not in html
    # Helix send bar is shared (outside fallback) so Embed can send without Twitch iframe login.
    assert 'id="send-form"' in html
    assert html.index('id="fallback-wrap"') < html.index('id="send-form"')
    assert 'id="send-feedback"' in html
    assert 'id="embed-composer-mask"' not in html
    assert "embed-composer-mask" not in (WEBAPP_DIR / "style.css").read_text(
        encoding="utf-8"
    )
    assert "embedHint" in (WEBAPP_DIR / "app.js").read_text(encoding="utf-8")
    assert "showSendFeedback" in (WEBAPP_DIR / "app.js").read_text(encoding="utf-8")
    assert "notifySend" in (WEBAPP_DIR / "app.js").read_text(encoding="utf-8")
    assert "SecureStorage" in (WEBAPP_DIR / "app.js").read_text(encoding="utf-8")
    assert "DeviceStorage" in (WEBAPP_DIR / "app.js").read_text(encoding="utf-8")
    assert "addToHomeScreen" in (WEBAPP_DIR / "app.js").read_text(encoding="utf-8")
    assert "checkHomeScreenStatus" in (WEBAPP_DIR / "app.js").read_text(
        encoding="utf-8"
    )
    assert 'id="btn-home"' in (WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
    assert validate_webapp_init_data("") is None
    assert validate_webapp_init_data("hash=deadbeef") is None
    import asyncio
    import hashlib
    import hmac as _hmac
    import json as _json
    import time as _time
    from urllib.parse import urlencode as _urlencode
    from unittest.mock import AsyncMock, patch

    _tok = "123456:TEST_TOKEN_FOR_SELF_CHECK"
    with patch("chat_webapp.TELEGRAM_BOT_TOKEN", _tok):
        _user = _json.dumps(
            {"id": 7, "first_name": "T", "username": "t", "language_code": "ru"},
            separators=(",", ":"),
        )
        _base = {
            "auth_date": str(int(_time.time())),
            "query_id": "AATest",
            "user": _user,
        }

        def _sign(pairs: dict[str, str]) -> str:
            check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
            secret = _hmac.new(b"WebAppData", _tok.encode(), hashlib.sha256).digest()
            return _hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()

        no_sig = dict(_base)
        no_sig["hash"] = _sign(no_sig)
        assert validate_webapp_init_data(_urlencode(no_sig))["id"] == 7

        sig_out = dict(_base)
        sig_out["hash"] = _sign(sig_out)
        sig_out["signature"] = "dGVzdC1zaWc"
        assert validate_webapp_init_data(_urlencode(sig_out))["id"] == 7

        sig_in = dict(_base)
        sig_in["signature"] = "dGVzdC1zaWc"
        sig_in["hash"] = _sign(sig_in)
        assert validate_webapp_init_data(_urlencode(sig_in))["id"] == 7

    with patch("chat_webapp.PUBLIC_BASE_URL", "https://example.com"), patch(
        "chat_webapp.TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_FOR_SELF_CHECK"
    ):
        from telegram.error import NetworkError

        from handlers.settings import (
            ensure_private_bot_commands,
            ensure_stream_chat_menu_buttons_for_all,
            set_default_stream_chat_menu_button,
            sync_all_stream_chat_menu_buttons,
            sync_stream_chat_menu_button,
        )

        from telegram import MenuButtonCommands

        mock_bot = AsyncMock()
        asyncio.run(set_default_stream_chat_menu_button(mock_bot))
        assert mock_bot.set_chat_menu_button.await_count == 1
        default_kwargs = mock_bot.set_chat_menu_button.await_args.kwargs
        assert "chat_id" not in default_kwargs
        assert isinstance(default_kwargs["menu_button"], MenuButtonCommands)

        cmd_bot = AsyncMock()
        with patch("config.ADMIN_USER_IDS", [42]):
            asyncio.run(ensure_private_bot_commands(cmd_bot))
        assert cmd_bot.set_my_commands.await_count >= 1
        public_calls = [
            c
            for c in cmd_bot.set_my_commands.await_args_list
            if "admin" not in [x.command for x in c.args[0]]
        ]
        assert public_calls, "public private-chat commands must exclude /admin"
        first_cmds = public_calls[0].args[0]
        assert [c.command for c in first_cmds] == [
            "start",
            "new",
            "import",
            "list",
            "history",
            "other",
            "settings",
            "help",
        ]
        admin_calls = [
            c
            for c in cmd_bot.set_my_commands.await_args_list
            if [x.command for x in c.args[0]][-1:] == ["admin"]
        ]
        assert admin_calls, "/admin must be registered for ADMIN_USER_IDS chat scope"
        assert [c.command for c in admin_calls[0].args[0]][-1] == "admin"
        admin_scope = admin_calls[0].kwargs.get("scope")
        assert admin_scope is not None
        assert int(getattr(admin_scope, "chat_id", 0)) == 42
        with patch(
            "handlers.settings.ensure_private_bot_commands", new_callable=AsyncMock
        ) as ens_cmds, patch(
            "handlers.settings.set_default_stream_chat_menu_button",
            new_callable=AsyncMock,
        ) as ens_def, patch(
            "handlers.settings.sync_all_stream_chat_menu_buttons",
            new_callable=AsyncMock,
        ) as ens_all:
            asyncio.run(
                ensure_stream_chat_menu_buttons_for_all(AsyncMock(), AsyncMock())
            )
            assert ens_cmds.await_count == 1
            assert ens_def.await_count == 1
            assert ens_all.await_count == 1

        from telegram.error import BadRequest, Forbidden

        retry_bot = AsyncMock()
        retry_bot.set_chat_menu_button.side_effect = [
            NetworkError("blip"),
            None,
        ]

        class _RetryDb:
            def get_user_locale(self, uid):
                return "ru"

            def is_bot_blocked(self, uid):
                return False

        with patch("handlers.settings.asyncio.sleep", new_callable=AsyncMock):
            asyncio.run(sync_stream_chat_menu_button(retry_bot, _RetryDb(), 99))
        assert retry_bot.set_chat_menu_button.await_count == 2
        assert isinstance(
            retry_bot.set_chat_menu_button.await_args.kwargs["menu_button"],
            MenuButtonCommands,
        )

        # Deactivated Telegram account: mark blocked, no ERROR spam / no retry storm.
        dead_bot = AsyncMock()
        dead_bot.set_chat_menu_button.side_effect = Forbidden(
            "Forbidden: user is deactivated"
        )

        class _DeadDb:
            def __init__(self):
                self.blocked = False

            def get_user_locale(self, uid):
                return "ru"

            def is_bot_blocked(self, uid):
                return self.blocked

            def set_bot_blocked(self, uid, blocked):
                self.blocked = bool(blocked)

            def pause_delivery_for_chat(self, chat_id):
                return 0

        dead_db = _DeadDb()
        with patch("analytics.capture") as capture_block, patch(
            "analytics.capture_exception"
        ) as capture_exc:
            asyncio.run(sync_stream_chat_menu_button(dead_bot, dead_db, 7574175793))
        assert dead_db.blocked is True
        assert capture_exc.call_count == 0
        assert capture_block.call_count == 1
        assert capture_block.call_args.args[0] == 7574175793
        assert capture_block.call_args.args[1] == "bot_unreachable_detected"
        assert capture_block.call_args.args[2]["source"] == "stream_chat_menu"

        # BadRequest subclasses NetworkError in PTB — must soft-handle, not retry.
        gone_bot = AsyncMock()
        gone_bot.set_chat_menu_button.side_effect = BadRequest("User not found")
        gone_db = _DeadDb()
        with patch("handlers.settings.asyncio.sleep", new_callable=AsyncMock) as sleep_m, patch(
            "analytics.capture"
        ) as capture_block, patch("analytics.capture_exception") as capture_exc:
            asyncio.run(sync_stream_chat_menu_button(gone_bot, gone_db, 8809384391))
        assert gone_db.blocked is True
        assert gone_bot.set_chat_menu_button.await_count == 1
        assert sleep_m.await_count == 0
        assert capture_exc.call_count == 0
        assert capture_block.call_count == 1
        assert capture_block.call_args.args[1] == "bot_unreachable_detected"

        # Already blocked: skip Telegram call entirely.
        skip_bot = AsyncMock()

        class _BlockedDb:
            def is_bot_blocked(self, uid):
                return True

            def get_user_locale(self, uid):
                return "ru"

        asyncio.run(sync_stream_chat_menu_button(skip_bot, _BlockedDb(), 1))
        assert skip_bot.set_chat_menu_button.await_count == 0

        class _FakeDb:
            def get_notify_user_ids(self):
                return [11, 12]

            def is_bot_blocked(self, uid):
                return uid == 12

            def get_user_locale(self, uid):
                return "ru"

        with patch(
            "handlers.settings.sync_stream_chat_menu_button",
            new_callable=AsyncMock,
        ) as sync_one:
            asyncio.run(sync_all_stream_chat_menu_buttons(AsyncMock(), _FakeDb()))
            assert sync_one.await_count == 1
            assert sync_one.await_args.args[2] == 11

        assert chat_webapp_url(lang="ru") == "https://example.com/app/chat/?lang=ru"
        assert chat_webapp_url() == "https://example.com/app/chat/"
        tok = make_webapp_token(42)
        assert validate_webapp_token(tok) == 42
        assert validate_webapp_token("1:1:dead") is None
        tok_ru = make_webapp_token(42, lang="ru")
        from chat_webapp import parse_webapp_token

        uid, loc = parse_webapp_token(tok_ru)
        assert uid == 42 and loc == "ru"
        url = chat_webapp_url(lang="ru", user_id=42)
        assert "lang=ru" in url and "t=" in url
        from chat_webapp import stream_chat_menu_inline_button

        chat_btn = stream_chat_menu_inline_button("ru", user_id=42)
        assert chat_btn.web_app is not None and "t=" in chat_btn.web_app.url
        from i18n import other_menu_inline as _other_inline

        other_panel = _other_inline("ru", user_id=42)
        other_chat_btn = next(
            b
            for row in other_panel.inline_keyboard
            for b in row
            if getattr(b, "web_app", None)
        )
        assert "t=" in other_chat_btn.web_app.url
        from types import SimpleNamespace

        from bot import _alert_chat_button_markup

        chat_flag_markup = _alert_chat_button_markup(
            SimpleNamespace(
                attach_chat_button=True,
                dest_type="dm",
                twitch_username="SomeStreamer",
                owner_id=42,
                custom_buttons="[]",
                attach_live_remind_button=False,
            ),
            "ru",
        )
        assert chat_flag_markup is None
        # Dedicated WEBAPP_TOKEN_KEY rejects tokens signed with the bot token alone.
        with patch("chat_webapp.WEBAPP_TOKEN_KEY", "dedicated-webapp-key"):
            dedicated = make_webapp_token(42)
            assert parse_webapp_token(dedicated)[0] == 42
        with patch("chat_webapp.WEBAPP_TOKEN_KEY", ""):
            bot_signed = make_webapp_token(42)
        with patch("chat_webapp.WEBAPP_TOKEN_KEY", "dedicated-webapp-key"):
            assert parse_webapp_token(bot_signed)[0] is None
        stream_btn_markup = _alert_chat_button_markup(
            SimpleNamespace(
                attach_chat_button=False,
                dest_type="dm",
                twitch_username="wes_play",
                owner_id=42,
                custom_buttons=(
                    '[{"text":"К стриму!","url":"https://www.twitch.tv/{username}"}]'
                ),
                attach_live_remind_button=False,
            ),
            "ru",
        )
        assert stream_btn_markup is not None
        stream_btn = stream_btn_markup.inline_keyboard[0][0]
        assert stream_btn.text == "К стриму!"
        assert stream_btn.url == "https://www.twitch.tv/wes_play"

        from handlers.delivery import (
            _alert_chat_button_markup as _delivery_alert_markup,
            _live_default_share_snapshot,
        )

        upcoming_sub = SimpleNamespace(
            attach_chat_button=False,
            attach_live_remind_button=True,
            dest_type="dm",
            twitch_username="SomeStreamer",
            twitch_user_id="42",
            owner_id=42,
            schedule_reminder_minutes=60,
            notify_on_live=False,
            notify_on_end=False,
            notify_on_category_change=False,
            custom_buttons="[]",
            id=7,
        )
        snap = _live_default_share_snapshot(upcoming_sub, "ru")
        assert snap["notify_on_live"] is True
        assert snap["schedule_reminder_minutes"] == 0
        assert "twitch.tv" in snap["message_template"] or "{username}" in snap[
            "message_template"
        ]
        # Without db/bot_username the live-remind share row is omitted; DM pause
        # callback does not need bot_username.
        bare = _delivery_alert_markup(upcoming_sub, "ru")
        assert bare is not None
        bare_cbs = [
            b.callback_data or "" for row in bare.inline_keyboard for b in row
        ]
        assert bare_cbs == ["alert_pause:7"]
        # With share token path: purpose must not clobber list-share token.
        with tempfile.TemporaryDirectory() as tmp:
            share_db = open_database(Path(tmp) / "live_remind.db")
            share_db.upsert_user(42)
            # Delivery keeps configured remind button without beta enrollment.
            list_token = share_db.ensure_alert_share_token(
                42, 7, {"notify_on_live": False, "schedule_reminder_minutes": 30}
            )
            remind_markup = _delivery_alert_markup(
                upcoming_sub, "ru", db=share_db, bot_username="TestBot"
            )
            assert remind_markup is not None
            flat = [b for row in remind_markup.inline_keyboard for b in row]
            urls = [b.url or "" for b in flat]
            assert any("share_" in u for u in urls)
            pause_cbs = [b.callback_data or "" for b in flat]
            assert any(cb == "alert_pause:7" for cb in pause_cbs)
            assert not any("start=pause_" in u for u in urls)
            group_upcoming = SimpleNamespace(**{**upcoming_sub.__dict__, "dest_type": "group"})
            group_remind = _delivery_alert_markup(
                group_upcoming, "ru", db=share_db, bot_username="TestBot"
            )
            assert group_remind is not None
            group_flat = [b for row in group_remind.inline_keyboard for b in row]
            group_urls = [b.url or "" for b in group_flat]
            group_cbs = [b.callback_data or "" for b in group_flat]
            assert any("share_" in u for u in group_urls)
            assert not any("start=pause_" in u for u in group_urls)
            assert not any(cb.startswith("alert_pause:") for cb in group_cbs)
            assert share_db.ensure_alert_share_token(
                42, 7, {"notify_on_live": False, "schedule_reminder_minutes": 30}
            ) == list_token
            loaded_list = share_db.get_alert_share_snapshot(list_token)
            assert loaded_list is not None
            assert loaded_list.get("notify_on_live") is False

        print("  chat / live-remind alert buttons OK")
        from chat_webapp import stream_chat_open_markup
        from i18n import new_sub_other_keyboard, other_menu

        priv_chat_kb = stream_chat_open_markup(
            "ru", "https://example.com/app/chat/", private=True
        )
        group_chat_kb = stream_chat_open_markup(
            "ru", "https://example.com/app/chat/", private=False
        )
        priv_chat_btn = priv_chat_kb.inline_keyboard[0][0]
        group_chat_btn = group_chat_kb.inline_keyboard[0][0]
        assert priv_chat_btn.web_app is not None and priv_chat_btn.url is None
        assert any(
            (b.callback_data or "") == "dm_menu"
            for row in priv_chat_kb.inline_keyboard
            for b in row
        )
        assert group_chat_btn.url and group_chat_btn.web_app is None
        # Прочее reply «Чат» and New→Other inline open Mini App (no callback message).
        other_chat = next(
            b
            for row in other_menu("ru").keyboard
            for b in row
            if b.text == tr("btn_chat", "ru")
        )
        assert other_chat.web_app is not None
        new_other_chat = next(
            b
            for row in new_sub_other_keyboard("ru").inline_keyboard
            for b in row
            if b.text == tr("btn_chat", "ru")
        )
        assert new_other_chat.web_app is not None
        assert new_other_chat.callback_data is None
    with tempfile.TemporaryDirectory() as chat_tmp:
        cdb = SqliteDatabase(Path(chat_tmp) / "chat.db")
        cdb.upsert_user(777)
        ensure_trial_expired(cdb, 777)
        assert chat_daily_send_limit(cdb, 777) is None
        assert cdb.get_chat_send_count(777, "2026-08-21") == 0
        assert cdb.increment_chat_send_count(777, "2026-08-21") == 1
        assert cdb.increment_chat_send_count(777, "2026-08-21") == 2
        cdb.upsert_chat_auth(
            777,
            twitch_user_id="1",
            twitch_login="viewer",
            refresh_token="refresh-token-value",
        )
        auth = cdb.get_chat_auth(777)
        assert auth is not None
        assert auth.twitch_login == "viewer"
        assert auth.refresh_token == "refresh-token-value"
        cdb.set_beta_enrollment(777, "stream-chat", True)
        assert chat_daily_send_limit(cdb, 777) is None

        import chat_webapp as cw

        cdb.upsert_user(779)
        ensure_trial_expired(cdb, 779)
        assert chat_daily_send_limit(cdb, 779) is None
        cdb.upsert_premium_channel(
            twitch_user_id="200",
            twitch_login="paidstreamer",
            display_name="Paid Streamer",
            owner_telegram_id=1,
            charge_id="pc_test",
            until_unix=int(time.time()) + 86400,
        )
        cdb.add_subscription(
            owner_id=779,
            twitch_username="marfapr",
            twitch_user_id="100",
            message_template="x",
            dest_type="dm",
            chat_id=779,
            thread_id=None,
            enabled=True,
        )

        class _FakeTwitchOther:
            def get_users_by_login(self, logins):
                ids = {"marfapr": "100", "paidstreamer": "200"}
                return {
                    login: {"id": ids[login], "login": login, "profile_image_url": ""}
                    for login in logins
                    if login in ids
                }

            def get_live_streams(self, uids):
                names = {"100": "marfapr", "200": "paidstreamer"}
                out = {}
                for uid in uids:
                    login = names.get(str(uid), f"u{uid}")
                    out[str(uid)] = {
                        "user_id": str(uid),
                        "user_login": login,
                        "user_name": login,
                        "title": "live",
                        "game_name": "Game",
                        "viewer_count": 42,
                    }
                return out

        fake = _FakeTwitchOther()
        with patch.object(cw, "_db", cdb), patch.object(cw, "_twitch", fake):
            other = cw._other_promo_streams(779, sub_logins={"marfapr"})
        assert len(other) == 1
        assert other[0]["login"] == "paidstreamer"
        # Full plan hides promo discovery.
        cdb.set_premium_permanent(779, True)
        with patch.object(cw, "_db", cdb), patch.object(cw, "_twitch", fake):
            assert cw._other_promo_streams(779, sub_logins=set()) == []

        # A repeated Mini App read reuses the previous Helix answer, so page
        # opens inside the window spend no further points of the app bucket.
        class _FakeTwitchReadCache:
            def __init__(self):
                self.user_calls = 0
                self.live_calls = 0

            def get_users_by_login(self, logins):
                self.user_calls += 1
                return {
                    login: {"id": "100", "login": login}
                    for login in logins
                    if login == "marfapr"
                }

            def get_live_streams(self, user_ids):
                self.live_calls += 1
                return {
                    str(uid): {"user_id": str(uid), "user_login": "marfapr"}
                    for uid in user_ids
                    if str(uid) == "100"
                }

        read_cache_twitch = _FakeTwitchReadCache()
        cw._users_cache.clear()
        cw._live_cache.clear()
        with patch.object(cw, "_twitch", read_cache_twitch):
            assert cw._cached_users_by_login(["Marfapr", "marfapr"]).keys() == {
                "marfapr"
            }
            assert read_cache_twitch.user_calls == 1
            assert cw._cached_users_by_login(["marfapr"])["marfapr"]["id"] == "100"
            assert read_cache_twitch.user_calls == 1
            # An unknown login is not cached, so a corrected name is fetched.
            assert cw._cached_users_by_login(["nobody"]) == {}
            assert cw._cached_users_by_login(["nobody"]) == {}
            assert read_cache_twitch.user_calls == 3
            assert cw._cached_live_streams(["100"]).keys() == {"100"}
            assert read_cache_twitch.live_calls == 1
            assert cw._cached_live_streams(["100", "200"]).keys() == {"100"}
            assert read_cache_twitch.live_calls == 2
            # An offline answer is reused as well.
            assert cw._cached_live_streams(["200"]) == {}
            assert read_cache_twitch.live_calls == 2
            # An entry past its window is fetched again.
            cw._users_cache["marfapr"] = (0.0, {"id": "100", "login": "marfapr"})
            assert cw._cached_users_by_login(["marfapr"])["marfapr"]["id"] == "100"
            assert read_cache_twitch.user_calls == 4
        cw._users_cache.clear()
        cw._live_cache.clear()

        # Relay send is bounded per Telegram user at Twitch's own chat rate:
        # over the window the request stops before any Helix call.
        from health import reset_http_rate_limits_for_tests

        class _FakeTwitchSend:
            def __init__(self):
                self.sent = 0
                self.resolved = 0

            def parse_username(self, raw):
                return (raw or "").strip().lower().lstrip("@")

            def get_user(self, login):
                self.resolved += 1
                return {"id": "100", "login": login}

            def refresh_user_token(self, refresh_token):
                return {"access_token": "user-access", "refresh_token": refresh_token}

            def send_chat_message(self, access, *, broadcaster_id, sender_id, message):
                self.sent += 1
                return {"message_id": "m1"}

        reset_http_rate_limits_for_tests()
        send_twitch = _FakeTwitchSend()
        _send_tok = "123456:TEST_TOKEN_FOR_SELF_CHECK"

        def _signed_init_data(user_id: int) -> str:
            user_json = _json.dumps(
                {"id": user_id, "first_name": "T", "username": "t"},
                separators=(",", ":"),
            )
            pairs = {
                "auth_date": str(int(_time.time())),
                "query_id": "AATestSend",
                "user": user_json,
            }
            check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
            secret = _hmac.new(
                b"WebAppData", _send_tok.encode(), hashlib.sha256
            ).digest()
            pairs["hash"] = _hmac.new(
                secret, check.encode(), hashlib.sha256
            ).hexdigest()
            return _urlencode(pairs)

        with patch.object(cw, "TELEGRAM_BOT_TOKEN", _send_tok), patch.object(
            cw, "_db", cdb
        ), patch.object(cw, "_twitch", send_twitch), patch.object(
            cw.logger, "warning"
        ) as warn_log:
            chat_token = cw.make_webapp_token(777)
            init777 = _signed_init_data(777)
            # URL token alone must not send — initData required.
            status, body = cw.api_send(
                token=chat_token, broadcaster_login="marfapr", message="hello"
            )
            assert status == 401 and body["error"] == "unauthorized"
            assert send_twitch.sent == 0
            for _ in range(cw._CHAT_SEND_LIMIT):
                status, body = cw.api_send(
                    token=chat_token,
                    init_data=init777,
                    broadcaster_login="marfapr",
                    message="hello",
                )
                assert status == 200 and body["ok"] is True
            assert send_twitch.sent == cw._CHAT_SEND_LIMIT
            status, body = cw.api_send(
                token=chat_token,
                init_data=init777,
                broadcaster_login="marfapr",
                message="hello",
            )
            assert status == 429 and body["error"] == "rate_limited"
            assert body["retry_after"] == int(cw._CHAT_SEND_WINDOW_SEC)
            assert send_twitch.sent == cw._CHAT_SEND_LIMIT
            assert send_twitch.resolved == cw._CHAT_SEND_LIMIT
            assert warn_log.call_count == 1
        reset_http_rate_limits_for_tests()

        # Mini App reads spend Helix points from the app-token bucket that stream
        # polling also uses; they shed per Telegram user and across all users,
        # before any Helix call.
        class _CountingTwitch:
            def __init__(self):
                self.helix_calls = 0

            def parse_username(self, raw):
                return (raw or "").strip().lower().lstrip("@")

            def get_users_by_login(self, logins):
                self.helix_calls += 1
                return {
                    login: {"id": "100", "login": login, "profile_image_url": ""}
                    for login in logins
                    if login == "marfapr"
                }

            def get_live_streams(self, uids):
                self.helix_calls += 1
                return {
                    str(uid): {
                        "user_id": str(uid),
                        "user_login": "marfapr",
                        "user_name": "marfapr",
                        "title": "live",
                        "game_name": "Game",
                        "viewer_count": 1,
                    }
                    for uid in uids
                }

            def get_user(self, login):
                self.helix_calls += 1
                return {"id": "100", "login": login, "profile_image_url": ""}

        cdb.set_beta_enrollment(779, "stream-chat", True)
        reset_http_rate_limits_for_tests()
        read_twitch = _CountingTwitch()
        with patch.object(
            cw, "TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_FOR_SELF_CHECK"
        ), patch.object(cw, "_db", cdb), patch.object(cw, "_twitch", read_twitch):
            read_token = cw.make_webapp_token(779)
            status, body = cw.api_online(token=read_token)
            assert status == 200 and body["ok"] is True
            per_call = read_twitch.helix_calls
            assert per_call >= 2
            for _ in range(cw._CHAT_READ_LIMIT - 1):
                status, body = cw.api_online(token=read_token)
                assert status == 200 and body["ok"] is True
            # A response cache shortens the spend, so the cap and the zero spend
            # of the shed call are what this case asserts.
            spent = read_twitch.helix_calls
            assert per_call <= spent <= cw._CHAT_READ_LIMIT * per_call
            status, body = cw.api_online(token=read_token)
            assert status == 429 and body["error"] == "rate_limited"
            assert body["retry_after"] == int(cw._CHAT_READ_WINDOW_SEC)
            assert read_twitch.helix_calls == spent
            # api_resolve shares the same per-user window and sheds too.
            status, body = cw.api_resolve(token=read_token, query="marfapr")
            assert status == 429 and body["error"] == "rate_limited"
            assert read_twitch.helix_calls == spent
        # The per-user window stays, so one client loop cannot spend the share
        # that other users' reads and the rest of the bot need.
        reset_http_rate_limits_for_tests()
        for _ in range(cw._CHAT_READ_LIMIT):
            assert cw._chat_read_allowed(5000, path="/app/chat/api/online")
        assert not cw._chat_read_allowed(5000, path="/app/chat/api/online")
        # A drained user does not shed another user: the shared spend is the
        # Helix app-token budget in twitch.py, not a counter in chat_webapp.
        assert cw._chat_read_allowed(5001, path="/app/chat/api/online")
        reset_http_rate_limits_for_tests()

        # A read that the shared Helix budget sheds answers HTTP 429 with the
        # wait the budget reports, and spends no Twitch call.
        class _DryBudgetTwitch(_CountingTwitch):
            def get_users_by_login(self, logins):
                from twitch import HelixBudgetExhausted

                raise HelixBudgetExhausted(points=1, retry_after=7.4)

        with patch.object(cw, "_db", cdb), patch.object(
            cw, "_twitch", _DryBudgetTwitch()
        ):
            status, body = cw.api_resolve(token=read_token, query="drylane")
            assert status == 429 and body["error"] == "rate_limited", (status, body)
            assert body["retry_after"] == 8
            # A shed read spends none of that user's own window: the refusal is
            # the budget's, so many shed reads leave the user admitted.
            for _ in range(cw._CHAT_READ_LIMIT + 1):
                status, body = cw.api_resolve(token=read_token, query="drylane")
                assert status == 429 and body["error"] == "rate_limited"
            assert cw._chat_read_allowed(779, path="/app/chat/api/online")
        reset_http_rate_limits_for_tests()

    # Free user cannot enable a non-live alert without alert_types.
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from handlers.subscriptions import on_toggle

    with tempfile.TemporaryDirectory() as toggle_tmp:
        tdb = SqliteDatabase(Path(toggle_tmp) / "toggle.db")
        tdb.upsert_user(4242)
        end_id = tdb.add_subscription(
            4242,
            "x",
            "1",
            "hi",
            "dm",
            4242,
            None,
            enabled=False,
            notify_on_live=False,
            notify_on_end=True,
        )
        query = AsyncMock()
        query.data = f"toggle:{end_id}"
        query.from_user = SimpleNamespace(id=4242)
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update = SimpleNamespace(callback_query=query)
        context = MagicMock()
        context.application.bot_data = {"db": tdb}
        context.bot = AsyncMock()
        context.user_data = {}
        with patch(
            "premium_handlers.send_premium_screen", new=AsyncMock()
        ), patch(
            "handlers.subscriptions.prem.has_feature",
            new=AsyncMock(return_value=False),
        ), patch(
            "handlers.subscriptions._refresh_current_subs_list",
            new=AsyncMock(),
        ):
            asyncio.run(on_toggle(update, context))
        assert tdb.get_subscription(end_id, 4242).enabled is False
        edited = query.edit_message_text.await_args.args[0]
        assert "Premium" in edited or "премиум" in edited.lower()

    # Crafted edit_set:delete_old must not bypass Premium (same as edit_f).
    from handlers.subscriptions import on_edit_set

    with tempfile.TemporaryDirectory() as edit_set_tmp:
        edb = SqliteDatabase(Path(edit_set_tmp) / "edit_set.db")
        edb.upsert_user(4343)
        sid = edb.add_subscription(
            4343,
            "chan",
            "2",
            "hi",
            "channel",
            -1001,
            None,
            enabled=True,
            delete_previous=False,
        )
        query = AsyncMock()
        query.data = f"edit_set:{sid}:delete_old:1"
        query.from_user = SimpleNamespace(id=4343)
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update = SimpleNamespace(callback_query=query)
        context = MagicMock()
        context.application.bot_data = {"db": edb}
        context.bot = AsyncMock()
        context.user_data = {}
        with patch(
            "premium_handlers.send_premium_screen", new=AsyncMock()
        ) as send_prem, patch(
            "handlers.subscriptions.prem.has_feature",
            new=AsyncMock(return_value=False),
        ):
            asyncio.run(on_edit_set(update, context))
        sub = edb.get_subscription(sid, 4343)
        assert sub is not None
        assert sub.delete_previous is False
        send_prem.assert_awaited()
        edited = query.edit_message_text.await_args.args[0]
        assert "Premium" in edited or "премиум" in edited.lower()

    # on_import_enable / on_toggle must answer callback before premium awaits
    # (Telegram expires query ids ~30s → BadRequest "Query is too old").
    import inspect as _inspect

    from handlers.subscriptions import on_import_enable, on_toggle

    for _fn in (on_import_enable, on_toggle):
        _src = _inspect.getsource(_fn)
        _answer_at = _src.find("await query.answer()")
        assert _answer_at > 0, f"{_fn.__name__} must answer callback"
        for _await_name in (
            "prem.has_premium",
            "prem.alert_type_entitled",
            "prem.can_enable_more_async",
        ):
            _hit = _src.find(_await_name)
            if _hit > 0:
                assert _answer_at < _hit, (
                    f"{_fn.__name__}: answer() must come before {_await_name}"
                )

    with tempfile.TemporaryDirectory() as imp_tmp:
        idb = SqliteDatabase(Path(imp_tmp) / "imp.db")
        idb.upsert_user(5151)
        sid = idb.add_subscription(
            5151,
            "impchan",
            "99",
            "hi",
            "dm",
            5151,
            None,
            enabled=False,
        )
        query = AsyncMock()
        query.data = f"imp_en:{sid}"
        query.from_user = SimpleNamespace(id=5151)
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update = SimpleNamespace(callback_query=query)
        context = MagicMock()
        context.application.bot_data = {
            "db": idb,
            "import_result_state": {
                5151: {"header": "imported", "sub_ids": [sid]},
            },
        }
        context.bot = AsyncMock()
        context.user_data = {}
        with patch(
            "handlers.subscriptions.prem.has_feature",
            new=AsyncMock(return_value=False),
        ), patch(
            "handlers.subscriptions.prem.is_free_chat_member",
            new=AsyncMock(return_value=False),
        ):
            asyncio.run(on_import_enable(update, context))
        query.answer.assert_awaited()
        assert idb.get_subscription(sid, 5151).enabled is True
        assert query.edit_message_text.await_count >= 1

    # Lucky Premium: every 100th user + monthly candidate filter.
    import premium_lucky as lucky
    from premium import get_status

    assert lucky.is_nth_milestone(200)
    assert not lucky.is_nth_milestone(190)
    assert lucky.nth_charge_id(200) == "lucky:nth:200"
    with tempfile.TemporaryDirectory() as lucky_tmp:
        ldb = SqliteDatabase(Path(lucky_tmp) / "lucky.db")
        for i in range(1, 100):
            ldb.upsert_user(10_000 + i)
        assert ldb.count_users() == 99
        winner = 10_200
        ldb.upsert_user(winner)
        assert ldb.count_users() == 100
        until = lucky.grant_lucky_month(
            ldb, winner, charge_id=lucky.nth_charge_id(100)
        )
        assert until is not None
        st = get_status(ldb, winner)
        assert st.stars_active
        assert st.stars_canceled
        assert st.stars_charge_id == "lucky:nth:100"
        # Duplicate charge id is a no-op.
        assert (
            lucky.grant_lucky_month(ldb, winner, charge_id=lucky.nth_charge_id(100))
            is None
        )
        paid = 10_300
        ldb.upsert_user(paid)
        ldb.set_premium_stars(
            paid, charge_id="tg_paid", until_unix=until + 10, canceled=False
        )
        ldb.upsert_user(10_301)
        ldb.set_bot_blocked(10_301, True)
        # Clear other free users so the monthly pick is deterministic.
        for i in range(1, 100):
            ldb.set_bot_blocked(10_000 + i, True)
        ldb.set_bot_blocked(winner, True)
        free = 10_400
        ldb.upsert_user(free)
        assert ldb.list_lucky_monthly_candidate_ids() == [free]
        bot = AsyncMock()
        with patch(
            "premium_lucky.is_free_chat_member",
            new=AsyncMock(return_value=False),
        ):
            picked = asyncio.run(
                lucky.pick_monthly_lucky_user(
                    bot, ldb, rng=__import__("random").Random(0)
                )
            )
        assert picked == free
        # FREE_CHAT_ID / «404» members are skipped.
        with patch(
            "premium_lucky.is_free_chat_member",
            new=AsyncMock(return_value=True),
        ):
            assert (
                asyncio.run(
                    lucky.pick_monthly_lucky_user(
                        bot, ldb, rng=__import__("random").Random(0)
                    )
                )
                is None
            )
        # Grandfathered (permanent) cannot receive a lucky grant.
        ldb.set_premium_permanent(free, True)
        assert lucky.is_grandfathered(ldb, free)
        assert (
            lucky.grant_lucky_month(ldb, free, charge_id="lucky:nth:999") is None
        )
        assert paid not in ldb.list_lucky_monthly_candidate_ids()
        assert 10_301 not in ldb.list_lucky_monthly_candidate_ids()
        assert tr("lucky_premium_nth", "ru", until="x")
        assert tr("lucky_premium_monthly", "ru", until="x")
        assert tr(
            "lucky_premium_admin",
            "ru",
            user_id=1,
            reason="r",
            until="x",
        )
        assert tr("lucky_premium_reason_nth", "ru", n=lucky.LUCKY_NTH_EVERY)
        assert tr("lucky_premium_reason_monthly", "ru", month="2026-10")

        _check_category_watch_digest_and_legacy()
    _check_broadcast_feedback_refresh()
    _check_broadcast_feedback_refresh_transient_failures()
    _check_broadcast_feedback_refresh_skips_undeliverable()
    _check_sent_broadcasts_pagination()
    _check_broadcast_poll_kicks_due_waves_nonblocking()
    _check_posthog_inbox_poll_network_blip()
    _check_posthog_admin_notify_transient_failure()
    _check_admin_alert_html_truncation()
    _check_admin_alert_posthog_spike_title()
    _check_admin_alert_poll_seen_after_delivery()


def _check_posthog_inbox_poll_network_blip() -> None:
    """Inbox poll: a DNS blip logs a warning, and the next poll still notifies."""
    import asyncio
    import socket
    import urllib.error
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from handlers.monitoring import poll_posthog_inbox_reports

    with tempfile.TemporaryDirectory() as tmp:
        seen_path = Path(tmp) / "posthog_seen_reports.json"
        seen_path.write_text(json.dumps(["old"]), encoding="utf-8")
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        ok_resp = MagicMock()
        ok_resp.read.return_value = json.dumps(
            {"results": [{"id": "new", "title": "New report"}]}
        ).encode()
        dns_error = urllib.error.URLError(
            socket.gaierror(-3, "Temporary failure in name resolution")
        )
        with (
            patch("config.POSTHOG_PERSONAL_API_KEY", "phx_test"),
            patch(
                "handlers.monitoring._posthog_seen_reports_path",
                return_value=seen_path,
            ),
            patch("urllib.request.urlopen", side_effect=[dns_error, ok_resp]),
            patch(
                "handlers.monitoring.notify_admins_posthog_issue",
                new=AsyncMock(return_value=True),
            ) as notify,
            patch("handlers.monitoring.logger") as log,
        ):
            asyncio.run(poll_posthog_inbox_reports(ctx))
            log.warning.assert_called_once()
            notify.assert_not_awaited()
            asyncio.run(poll_posthog_inbox_reports(ctx))
        notify.assert_awaited_once()
        assert notify.await_args.args[1]["fingerprint"] == "new"
        log.exception.assert_not_called()


def _check_posthog_admin_notify_transient_failure() -> None:
    """One admin NetworkError/RetryAfter must not cancel later admin DMs."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from telegram.error import NetworkError, RetryAfter

    from handlers.monitoring import notify_admins_posthog_issue

    bot = AsyncMock()
    bot.send_message.side_effect = [
        NetworkError("Bad Gateway"),
        RetryAfter(1),
        None,
    ]
    db = MagicMock()
    db.get_user_locale.return_value = "en"
    app = SimpleNamespace(bot=bot, bot_data={"db": db})
    payload = {
        "kind": "created",
        "name": "RetryAfter",
        "description": "",
        "url": "https://example.test/issue",
        "fingerprint": "fp-transient",
    }
    with (
        patch("config.ADMIN_USER_IDS", [1, 2, 3]),
        patch(
            "handlers.monitoring.should_notify_posthog_issue",
            return_value=True,
        ),
        patch("handlers.monitoring.mark_posthog_issue_notified") as mark,
        patch("translate.translate_text", side_effect=lambda s, **_: s),
    ):
        ok = asyncio.run(notify_admins_posthog_issue(app, payload))
    assert ok is True
    assert bot.send_message.await_count == 3
    mark.assert_called_once_with(payload)


def _check_admin_alert_html_truncation() -> None:
    """Long issue descriptions keep valid Telegram HTML, else resend as plain text."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from telegram.constants import ParseMode
    from handlers.monitoring import notify_admins_posthog_issue
    from translate import truncate_telegram_html

    def _assert_balanced(markup: str) -> None:
        stack: list[str] = []
        for match in re.finditer(r"<(/?)([a-zA-Z][a-zA-Z0-9-]{0,63})[^>]*>", markup):
            name = match.group(2).lower()
            if match.group(1):
                assert stack and stack.pop() == name, markup[-120:]
            else:
                stack.append(name)
        assert not stack, markup[-120:]

    # The observed cut: the code span opens before 1197 and closes after it.
    crossing = markdown_to_telegram_html("A" * 1190 + "`code`")
    assert len(crossing) > 1200
    cut = truncate_telegram_html(crossing, 1200)
    _assert_balanced(cut)
    assert cut.endswith("</code>")

    db = MagicMock()
    db.get_user_locale.return_value = "en"
    payload = {
        "kind": "created",
        "name": "Truncated body",
        "description": "A" * 1190 + "`code`",
        "url": "https://example.test/issue",
        "fingerprint": "fp-html-cut",
    }

    bot = AsyncMock()
    app = SimpleNamespace(bot=bot, bot_data={"db": db})
    with (
        patch("config.ADMIN_USER_IDS", [1]),
        patch("handlers.monitoring.should_notify_posthog_issue", return_value=True),
        patch("handlers.monitoring.mark_posthog_issue_notified") as mark,
        patch("translate.translate_text", side_effect=lambda s, **_: s),
    ):
        ok = asyncio.run(notify_admins_posthog_issue(app, payload))
    assert ok is True
    mark.assert_called_once_with(payload)
    assert bot.send_message.await_count == 1
    sent = bot.send_message.await_args.args[1]
    _assert_balanced(sent)
    assert bot.send_message.await_args.kwargs["parse_mode"] == ParseMode.HTML
    assert "</code>" in sent

    # A body Telegram still refuses goes out once more without parse_mode.
    refusing_bot = AsyncMock()
    refusing_bot.send_message.side_effect = [
        BadRequest(
            'Can\'t parse entities: can\'t find end tag corresponding to start tag "code"'
        ),
        None,
    ]
    refusing_app = SimpleNamespace(bot=refusing_bot, bot_data={"db": db})
    with (
        patch("config.ADMIN_USER_IDS", [1]),
        patch("handlers.monitoring.should_notify_posthog_issue", return_value=True),
        patch("handlers.monitoring.mark_posthog_issue_notified") as mark2,
        patch("translate.translate_text", side_effect=lambda s, **_: s),
    ):
        ok = asyncio.run(
            notify_admins_posthog_issue(
                refusing_app, dict(payload, fingerprint="fp-html-fallback")
            )
        )
    assert ok is True
    mark2.assert_called_once()
    assert refusing_bot.send_message.await_count == 2
    assert "parse_mode" not in refusing_bot.send_message.await_args.kwargs
    plain = refusing_bot.send_message.await_args.args[1]
    assert "<code>" not in plain
    assert "code" in plain


def _check_admin_alert_posthog_spike_title() -> None:
    """Spike payloads use posthog_issue_spiking title and include rate/baseline."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from handlers.monitoring import notify_admins_posthog_issue

    bot = AsyncMock()
    db = MagicMock()
    db.get_user_locale.return_value = "en"
    app = SimpleNamespace(bot=bot, bot_data={"db": db})
    payload = {
        "kind": "spiking",
        "name": "BurstError",
        "description": "",
        "url": "https://example.test/issue",
        "fingerprint": "fp-spike-title",
        "current_bucket_value": "12",
        "computed_baseline": "2",
    }
    with (
        patch("config.ADMIN_USER_IDS", [1]),
        patch("handlers.monitoring.should_notify_posthog_issue", return_value=True),
        patch("handlers.monitoring.mark_posthog_issue_notified"),
        patch("translate.translate_text", side_effect=lambda s, **_: s),
    ):
        ok = asyncio.run(notify_admins_posthog_issue(app, payload))
    assert ok is True
    sent = bot.send_message.await_args.args[1]
    assert "Error spike" in sent
    assert "12 / baseline 2" in sent


def _check_admin_alert_poll_seen_after_delivery() -> None:
    """Failed notify leaves the id unseen so the next poll retries."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from handlers.monitoring import poll_posthog_inbox_reports

    with tempfile.TemporaryDirectory() as tmp:
        seen_path = Path(tmp) / "posthog_seen_reports.json"
        seen_path.write_text(json.dumps(["seeded"]), encoding="utf-8")
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        ok_resp = MagicMock()
        ok_resp.read.return_value = json.dumps(
            {"results": [{"id": "rid-1", "title": "Report"}]}
        ).encode()
        notify = AsyncMock(side_effect=[False, True])
        with (
            patch("config.POSTHOG_PERSONAL_API_KEY", "phx_test"),
            patch(
                "handlers.monitoring._posthog_seen_reports_path",
                return_value=seen_path,
            ),
            patch("urllib.request.urlopen", return_value=ok_resp),
            patch(
                "handlers.monitoring.notify_admins_posthog_issue",
                new=notify,
            ),
        ):
            asyncio.run(poll_posthog_inbox_reports(ctx))
            assert "rid-1" not in ctx.application.bot_data["_posthog_seen_reports"]
            asyncio.run(poll_posthog_inbox_reports(ctx))
            assert "rid-1" in ctx.application.bot_data["_posthog_seen_reports"]
        assert notify.await_count == 2


def _check_broadcast_feedback_refresh() -> None:
    """Broadcast votes: a network error skips one delivery; shutdown stops the refresh."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from telegram.error import NetworkError

    from handlers.broadcast import _refresh_broadcast_feedback_keyboards

    class _Db:
        def get_broadcast_feedback_counts(self, broadcast_id):
            return 1, 0

        def get_broadcast_deliveries(self, broadcast_id):
            return [(1, 10), (2, 20), (3, 30)]

        def get_user_locales(self, user_ids):
            return {uid: "ru" for uid in user_ids}

    def _ctx(bot, running=True):
        app = SimpleNamespace(bot_data={"db": _Db()}, running=running)
        return SimpleNamespace(application=app, bot=bot)

    bot = AsyncMock()
    bot.edit_message_reply_markup.side_effect = [None, NetworkError("blip"), None]
    stopped_bot = AsyncMock()
    with patch("handlers.broadcast.asyncio.sleep", new_callable=AsyncMock):
        asyncio.run(_refresh_broadcast_feedback_keyboards(_ctx(bot), 16))
        asyncio.run(
            _refresh_broadcast_feedback_keyboards(_ctx(stopped_bot, running=False), 16)
        )
    assert bot.edit_message_reply_markup.await_count == 3
    assert stopped_bot.edit_message_reply_markup.await_count == 0


def _check_broadcast_feedback_refresh_transient_failures() -> None:
    """Broadcast votes: repeated timeouts stop the pass; the retry resumes stale deliveries."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from telegram.error import NetworkError, TimedOut

    import handlers.broadcast as broadcast

    deliveries = [(uid, uid * 10) for uid in range(1, 7)]

    class _Db:
        def get_broadcast_feedback_counts(self, broadcast_id):
            return 1, 0

        def get_broadcast_deliveries(self, broadcast_id):
            return deliveries

        def get_user_locales(self, user_ids):
            return {uid: "ru" for uid in user_ids}

    def _ctx(bot):
        app = SimpleNamespace(bot_data={"db": _Db()}, running=True)
        return SimpleNamespace(application=app, bot=bot)

    def _edited(bot):
        return [c.kwargs["chat_id"] for c in bot.edit_message_reply_markup.await_args_list]

    outage_bot = AsyncMock()
    outage_bot.edit_message_reply_markup.side_effect = [
        None,
        TimedOut(),
        NetworkError("Bad Gateway"),
        TimedOut(),
    ]
    flaky_bot = AsyncMock()
    flaky_bot.edit_message_reply_markup.side_effect = [
        None,
        TimedOut(),
        None,
        NetworkError("Bad Gateway"),
        TimedOut(),
        None,
        None,
        None,
        None,
    ]
    with patch("handlers.broadcast.asyncio.sleep", new_callable=AsyncMock):
        failed = asyncio.run(
            broadcast._refresh_broadcast_feedback_keyboards(_ctx(outage_bot), 16)
        )
        broadcast._feedback_refresh_pending[16] = False
        asyncio.run(broadcast._run_broadcast_feedback_refresh(_ctx(flaky_bot), 16))
    assert _edited(outage_bot) == [1, 2, 3, 4]
    assert failed == deliveries[1:]
    assert _edited(flaky_bot) == [1, 2, 3, 4, 5, 6, 2, 4, 5]
    assert 16 not in broadcast._feedback_refresh_pending


def _check_broadcast_poll_kicks_due_waves_nonblocking() -> None:
    """Due waves are kicked as create_task; an in-flight older wave does not block a newer one."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import patch

    import handlers.broadcast as broadcast

    now = datetime.now(timezone.utc)
    older = SimpleNamespace(
        id=101,
        msg_type="other",
        text="old",
        scheduled_at=(now - timedelta(hours=2)).isoformat(),
        created_by=1,
        recipient_ids="1",
        sent_utc_offsets="",
        sent_count=0,
    )
    newer = SimpleNamespace(
        id=102,
        msg_type="other",
        text="new",
        scheduled_at=(now - timedelta(minutes=5)).isoformat(),
        created_by=1,
        recipient_ids="2",
        sent_utc_offsets="",
        sent_count=0,
    )
    kicked: list[tuple[int, int]] = []

    class _Db:
        def get_unsent_scheduled_broadcasts(self):
            return [older, newer]

        def get_broadcast_sent_offsets(self, broadcast_id):
            return set()

    def _waves(db, item):
        # Both due in the past; distinct offsets so claims do not collide.
        off = 180 if item.id == 101 else 120
        return [(off, now - timedelta(minutes=1))]

    def _kick(context, item, utc_offset):
        kicked.append((item.id, int(utc_offset)))
        return True

    bot_data = {
        "db": _Db(),
        "sending_broadcasts": set(),
        # Older wave already claimed/in-flight — kick helper would no-op if we
        # used real claims; we stub _kick and still expect both ids requested.
        "sending_broadcast_waves": {(101, 180)},
    }
    tasks: list[str] = []
    app = SimpleNamespace(
        bot_data=bot_data,
        create_task=lambda coro, **kw: tasks.append(kw.get("name") or ""),
    )
    ctx = SimpleNamespace(application=app, bot=None)
    with (
        patch.object(broadcast, "_broadcast_waves", _waves),
        patch.object(broadcast, "_kick_broadcast_wave", _kick),
    ):
        asyncio.run(broadcast.process_scheduled_broadcasts(ctx))
    assert kicked == [(101, 180), (102, 120)], kicked


def _check_broadcast_feedback_refresh_skips_undeliverable() -> None:
    """Hourly refresh: past the edit window and unchanged counts send no edit."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from telegram.error import BadRequest

    import handlers.broadcast as broadcast

    now = datetime.now(timezone.utc)
    counts = {7: (1, 0), 8: (0, 0)}

    class _Db:
        def get_sent_broadcasts(self, retention_days=None):
            return [
                SimpleNamespace(id=7, sent_at=(now - timedelta(hours=1)).isoformat()),
                SimpleNamespace(id=8, sent_at=(now - timedelta(hours=49)).isoformat()),
            ]

        def get_broadcast_feedback_counts(self, broadcast_id):
            return counts[broadcast_id]

        def get_broadcast_deliveries(self, broadcast_id):
            return [(1, 10), (2, 20)] if broadcast_id == 7 else [(3, 30)]

        def get_user_locales(self, user_ids):
            return {uid: "ru" for uid in user_ids}

    bot = AsyncMock()
    app = SimpleNamespace(bot_data={"db": _Db()}, running=True)
    ctx = SimpleNamespace(application=app, bot=bot)
    edited = lambda: [c.kwargs["chat_id"] for c in bot.edit_message_reply_markup.await_args_list]

    broadcast._feedback_pushed_counts.clear()
    with patch("handlers.broadcast.asyncio.sleep", new_callable=AsyncMock):
        asyncio.run(broadcast.refresh_broadcast_feedback_keyboards(ctx))
        assert edited() == [1, 2], edited()
        # Same counts again: nothing to push, and the 49h broadcast stays skipped.
        asyncio.run(broadcast.refresh_broadcast_feedback_keyboards(ctx))
        assert edited() == [1, 2], edited()
        # A vote changes the counts; the pass pushes them again.
        counts[7] = (2, 0)
        asyncio.run(broadcast.refresh_broadcast_feedback_keyboards(ctx))
        assert edited() == [1, 2, 1, 2], edited()
        # An unchanged markup is not a failure; a real refusal is counted.
        bot.edit_message_reply_markup.reset_mock()
        bot.edit_message_reply_markup.side_effect = [
            BadRequest("Message is not modified"),
            BadRequest("Message can't be edited"),
        ]
        with patch.object(broadcast.logger, "warning") as warn:
            stale = asyncio.run(
                broadcast._refresh_broadcast_feedback_keyboards(ctx, 7)
            )
        # A retry of a stale subset leaves the other keyboards behind, so it
        # must not mark the whole broadcast as current.
        broadcast._feedback_pushed_counts.clear()
        bot.edit_message_reply_markup.side_effect = None
        with patch.object(broadcast.logger, "warning"):
            asyncio.run(
                broadcast._refresh_broadcast_feedback_keyboards(ctx, 7, [(1, 10)])
            )
        retry_recorded = 7 in broadcast._feedback_pushed_counts
    assert stale == [], stale
    assert warn.call_count == 1, warn.call_args_list
    assert warn.call_args.args == (
        "Broadcast %s feedback refresh: Telegram refused %s of %s deliveries",
        7,
        1,
        2,
    ), warn.call_args
    assert retry_recorded is False, broadcast._feedback_pushed_counts
    broadcast._feedback_pushed_counts.clear()


def _check_sent_broadcasts_pagination() -> None:
    """Sent broadcasts: newest first, 5 per page, «load more» on the last."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import handlers.broadcast as broadcast

    items = [
        SimpleNamespace(
            id=i,
            msg_type="other",
            text=f"m{i}",
            scheduled_at=f"2026-01-0{i}T10:00:00+00:00",
            sent_at=f"2026-01-0{i}T10:00:00+00:00",
            recipient_ids="",
            pin_message=False,
        )
        for i in range(1, 8)
    ]

    class _Db:
        def get_sent_broadcasts(self, retention_days=None):
            return list(items)  # ASC: oldest first, handler reverses

        def get_broadcast_feedback_counts(self, broadcast_id):
            return (0, 0)

        def get_user_locale(self, user_id):
            return "ru"

    def _callbacks(markup) -> list[str]:
        if not markup or not getattr(markup, "inline_keyboard", None):
            return []
        return [
            b.callback_data or ""
            for row in markup.inline_keyboard
            for b in row
        ]

    async def _run(offset: int):
        bot = AsyncMock()
        app = SimpleNamespace(bot_data={"db": _Db()}, running=True)
        ctx = SimpleNamespace(application=app, bot=bot)
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_message=SimpleNamespace(reply_text=AsyncMock()),
        )
        await broadcast._send_sent_broadcasts_page(update, ctx, offset)
        return bot.send_message.await_args_list

    calls1 = asyncio.run(_run(0))
    texts1 = [c.args[1] for c in calls1]
    assert [t.split(" ", 1)[0] for t in texts1] == ["#7", "#6", "#5", "#4", "#3"]
    more = [
        cb
        for c in calls1
        for cb in _callbacks(c.kwargs.get("reply_markup"))
        if cb.startswith("menu_broadcast:sent_more:")
    ]
    assert more == ["menu_broadcast:sent_more:5"], more
    # «Load more» sits on the last (oldest of the page) message only.
    last_cbs = _callbacks(calls1[-1].kwargs.get("reply_markup"))
    assert "menu_broadcast:sent_more:5" in last_cbs
    assert all(
        "menu_broadcast:sent_more:" not in cb
        for c in calls1[:-1]
        for cb in _callbacks(c.kwargs.get("reply_markup"))
    )

    calls2 = asyncio.run(_run(5))
    texts2 = [c.args[1] for c in calls2]
    assert [t.split(" ", 1)[0] for t in texts2] == ["#2", "#1"]
    assert not any(
        cb.startswith("menu_broadcast:sent_more:")
        for c in calls2
        for cb in _callbacks(c.kwargs.get("reply_markup"))
    )


def _check_category_watch_digest_and_legacy() -> None:
    """Game alerts: search-format digest (≤5); 1h cooldown; legacy prefs rows work."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from handlers.notifications import (
        CATEGORY_WATCH_COOLDOWN_MINUTES,
        _WATCH_CATEGORY_NOTIFY_CAP,
        _category_watch_cooling_down,
        _check_category_watch_alerts,
        category_watch_cooldown_minutes,
    )
    from handlers.subscriptions import _alert_type_from_sub
    from handlers.watch import _format_watch_suggestions
    from i18n import t

    assert _WATCH_CATEGORY_NOTIFY_CAP == 5
    assert CATEGORY_WATCH_COOLDOWN_MINUTES == 60

    prefs = WatchPrefs(
        categories=[{"id": "509658", "name": "Just Chatting"}],
        min_viewers=0,
        max_viewers=None,
        language=None,
        tags=[],
        exclude_mature=True,
    )
    prefs_json = dump_category_watch_prefs(prefs)
    # Pre–button-move row: prefs column set (from_watch_suggest may be True).
    legacy = SimpleNamespace(
        id=1,
        owner_id=42,
        enabled=True,
        category_watch_prefs=prefs_json,
        category_watch_live_ids='["old"]',
        category_watch_primed=True,
        from_watch_suggest=True,
        notify_on_drops=False,
        notify_on_category_change=False,
        notify_on_end=False,
        notify_on_live=True,
        schedule_reminder_minutes=0,
        twitch_username="Just Chatting",
        twitch_user_id="cw:42:old",
        message_template=tr("import_default_template", "ru"),
        dest_type="dm",
        chat_id=42,
        thread_id=None,
        delete_previous=False,
        disable_link_preview=True,
        attach_chat_button=False,
        attach_live_remind_button=False,
        image_file_id=None,
        image_position="",
        suppress_repeat_minutes=0,
        notify_cooldown_until=None,
    )
    assert is_category_watch_sub(legacy)  # type: ignore[arg-type]
    assert _alert_type_from_sub(legacy) == "game"  # type: ignore[arg-type]
    assert category_watch_cooldown_minutes(legacy) == 0  # type: ignore[arg-type]
    legacy_60 = SimpleNamespace(**{**legacy.__dict__, "suppress_repeat_minutes": 60})
    assert category_watch_cooldown_minutes(legacy_60) == 60  # type: ignore[arg-type]
    legacy_3h = SimpleNamespace(**{**legacy.__dict__, "suppress_repeat_minutes": 180})
    assert category_watch_cooldown_minutes(legacy_3h) == 180  # type: ignore[arg-type]
    assert not _category_watch_cooling_down(legacy)  # type: ignore[arg-type]
    cooling = SimpleNamespace(
        suppress_repeat_minutes=60,
        notify_cooldown_until=(
            datetime.now(timezone.utc) + timedelta(minutes=30)
        ).isoformat(),
    )
    assert _category_watch_cooling_down(cooling)  # type: ignore[arg-type]

    streams = [
        {
            "user_id": str(i),
            "user_login": f"u{i}",
            "user_name": f"U{i}",
            "title": f"T{i}",
            "game_name": "Just Chatting",
            "viewer_count": 100 - i,
        }
        for i in range(1, 8)
    ]
    db_mock = MagicMock()
    text = _format_watch_suggestions(
        streams[:5], prefs, "ru", db=db_mock, include_prefs=True
    )
    assert t("watch_suggest_header", "ru") in text
    assert "1. <b>U1</b>" in text
    assert "5. <b>U5</b>" in text
    assert "6. <b>U6</b>" not in text
    assert 'href="https://www.twitch.tv/u1"' in text
    assert "@u1" not in text

    sent: list[dict] = []

    async def _capture_send(bot, db, sub, body, **kwargs):
        sent.append({"text": body, "kwargs": kwargs, "sub_id": sub.id})
        return True

    twitch = MagicMock()
    twitch.get_streams_by_game.return_value = streams
    application = MagicMock()
    application.bot_data = {"db": MagicMock(), "twitch": twitch}
    bot = AsyncMock()
    ctx = MagicMock()
    ctx.application = application
    ctx.bot = bot

    db = application.bot_data["db"]
    db.get_user_locale.return_value = "ru"
    db.set_category_watch_live_state = MagicMock()
    db.set_notify_cooldown = MagicMock()

    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._send_notification",
            new=AsyncMock(side_effect=_capture_send),
        ),
        patch(
            "handlers.watch._premium_channel_badge_html",
            return_value="",
        ),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [legacy]))  # type: ignore[list-item]

    assert len(sent) == 1
    assert sent[0]["sub_id"] == 1
    body = sent[0]["text"]
    assert t("watch_suggest_header", "ru") in body
    assert body.count('href="https://www.twitch.tv/') == 5
    assert "@u1" not in body
    assert sent[0]["kwargs"].get("parse_mode")
    db.set_category_watch_live_state.assert_called()
    # suppress=0 → no cooldown after send
    db.set_notify_cooldown.assert_not_called()

    sent.clear()
    db.set_notify_cooldown.reset_mock()
    db.set_category_watch_live_state.reset_mock()
    with_default = SimpleNamespace(
        **{
            **legacy.__dict__,
            "suppress_repeat_minutes": CATEGORY_WATCH_COOLDOWN_MINUTES,
            "notify_cooldown_until": None,
            "category_watch_live_ids": '["old"]',
        }
    )
    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._send_notification",
            new=AsyncMock(side_effect=_capture_send),
        ),
        patch(
            "handlers.watch._premium_channel_badge_html",
            return_value="",
        ),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [with_default]))  # type: ignore[list-item]
    assert len(sent) == 1
    db.set_notify_cooldown.assert_called_once_with(1, CATEGORY_WATCH_COOLDOWN_MINUTES)

    sent.clear()
    db.set_notify_cooldown.reset_mock()
    db.set_category_watch_live_state.reset_mock()
    custom = SimpleNamespace(
        **{
            **legacy.__dict__,
            "suppress_repeat_minutes": 120,
            "notify_cooldown_until": None,
            "category_watch_live_ids": '["old"]',
        }
    )
    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._send_notification",
            new=AsyncMock(side_effect=_capture_send),
        ),
        patch(
            "handlers.watch._premium_channel_badge_html",
            return_value="",
        ),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [custom]))  # type: ignore[list-item]
    assert len(sent) == 1
    db.set_notify_cooldown.assert_called_once_with(1, 120)

    sent.clear()
    db.set_notify_cooldown.reset_mock()
    db.set_category_watch_live_state.reset_mock()
    cooling_sub = SimpleNamespace(
        **{
            **legacy.__dict__,
            "suppress_repeat_minutes": 60,
            "notify_cooldown_until": (
                datetime.now(timezone.utc) + timedelta(minutes=30)
            ).isoformat(),
            "category_watch_live_ids": '["old"]',
        }
    )
    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._send_notification",
            new=AsyncMock(side_effect=_capture_send),
        ),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [cooling_sub]))  # type: ignore[list-item]
    assert sent == []
    db.set_notify_cooldown.assert_not_called()
    db.set_category_watch_live_state.assert_not_called()

    # Empty Helix poll must not wipe live_ids (would re-notify next tick).
    sent.clear()
    db.set_notify_cooldown.reset_mock()
    db.set_category_watch_live_state.reset_mock()
    twitch.get_streams_by_game.return_value = []
    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._send_notification",
            new=AsyncMock(side_effect=_capture_send),
        ),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [legacy]))  # type: ignore[list-item]
    assert sent == []
    db.set_category_watch_live_state.assert_not_called()
    db.set_notify_cooldown.assert_not_called()

    # Partial fetch failure: no notify, no state rewrite.
    twitch.get_streams_by_game.side_effect = RuntimeError("helix down")
    db.set_category_watch_live_state.reset_mock()
    with patch(
        "handlers.notifications._send_notification",
        new=AsyncMock(side_effect=_capture_send),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [legacy]))  # type: ignore[list-item]
    assert sent == []
    db.set_category_watch_live_state.assert_not_called()
    twitch.get_streams_by_game.side_effect = None
    twitch.get_streams_by_game.return_value = streams

    # Digest delivery: skipped by realtime poll; prefs round-trip.
    digest_prefs = WatchPrefs(
        categories=[{"id": "509658", "name": "Just Chatting"}],
        delivery=CATEGORY_WATCH_DELIVERY_DIGEST,
    )
    assert category_watch_is_digest(digest_prefs)
    digest_json = dump_category_watch_prefs(digest_prefs)
    parsed = parse_category_watch_prefs(digest_json)
    assert parsed is not None and category_watch_is_digest(parsed)
    assert "delivery" in digest_json
    digest_sub = SimpleNamespace(
        **{
            **legacy.__dict__,
            "category_watch_prefs": digest_json,
            "category_watch_live_ids": '["old"]',
        }
    )
    sent.clear()
    db.set_category_watch_live_state.reset_mock()
    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._send_notification",
            new=AsyncMock(side_effect=_capture_send),
        ),
    ):
        asyncio.run(_check_category_watch_alerts(ctx, [digest_sub]))  # type: ignore[list-item]
    assert sent == []
    db.set_category_watch_live_state.assert_not_called()

    # Hourly digest job sends paginated page + "Show more" when >5 new streams.
    from handlers.notifications import check_category_watch_digest

    digest_bot = AsyncMock()
    digest_db = MagicMock()
    digest_db.get_enabled_category_watch_subscriptions.return_value = [digest_sub]
    digest_db.is_bot_blocked.return_value = False
    digest_db.get_user_locale.return_value = "ru"
    digest_db.set_category_watch_live_state = MagicMock()
    digest_twitch = MagicMock()
    digest_twitch.get_streams_by_game.return_value = streams
    digest_app = MagicMock()
    digest_app.bot_data = {
        "db": digest_db,
        "twitch": digest_twitch,
        "category_watch_digest_in_flight": set(),
    }
    digest_ctx = MagicMock()
    digest_ctx.application = digest_app
    digest_ctx.bot = digest_bot
    with (
        patch(
            "handlers.notifications.filter_streams_for_watch",
            side_effect=lambda pooled, **kw: pooled,
        ),
        patch(
            "handlers.notifications._user_notifications_paused",
            return_value=False,
        ),
        patch(
            "handlers.watch._premium_channel_badge_html",
            return_value="",
        ),
    ):
        asyncio.run(check_category_watch_digest(digest_ctx))
    assert digest_bot.send_message.await_count == 1
    digest_call = digest_bot.send_message.await_args
    digest_text = (
        digest_call.kwargs.get("text")
        if digest_call.kwargs.get("text") is not None
        else (digest_call.args[1] if len(digest_call.args) > 1 else "")
    )
    assert t("category_watch_digest_header", "ru") in digest_text
    markup = digest_call.kwargs.get("reply_markup")
    assert markup is not None
    more_cbs = [
        b.callback_data or ""
        for row in markup.inline_keyboard
        for b in row
    ]
    assert any(c.startswith("cw_digest:more:") for c in more_cbs)
    digest_db.set_category_watch_live_state.assert_called()

    # Group-0 delivery handler must not run during the wizard ConversationHandler step.
    from handlers.watch import receive_watch_delivery_from_suggest

    suggest_ctx = MagicMock()
    suggest_ctx.user_data = {"watch_create_alert": True}
    suggest_update = MagicMock()
    with patch(
        "handlers.watch.receive_watch_delivery_callback",
        new=AsyncMock(),
    ) as cb:
        asyncio.run(receive_watch_delivery_from_suggest(suggest_update, suggest_ctx))
        cb.assert_not_awaited()
        suggest_ctx.user_data["watch_pending_create_from_suggest"] = True
        asyncio.run(receive_watch_delivery_from_suggest(suggest_update, suggest_ctx))
        cb.assert_awaited_once()

    _check_audio_watch()


def _check_audio_watch() -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    import beta as beta_mod
    from audio_watch import (
        ensure_pair_token,
        hash_pair_token,
        process_audio_watch_event,
    )
    from audio_watch_detect import (
        EVENT_RESOLVED,
        HOLD_SEC,
        PROBLEM_GAME_INAUDIBLE,
        PROBLEM_GAME_LOUDER,
        AudioWatchDetector,
    )
    from i18n import btn, new_sub_other_keyboard, other_menu_inline

    assert HOLD_SEC == 60.0
    det = AudioWatchDetector()
    t0 = 1000.0
    assert det.feed(t0, live=True, mic_db=-20, game_db=-5, game_muted=False) is None
    assert (
        det.feed(
            t0 + HOLD_SEC - 1,
            live=True,
            mic_db=-20,
            game_db=-5,
            game_muted=False,
        )
        is None
    )
    assert (
        det.feed(
            t0 + HOLD_SEC,
            live=True,
            mic_db=-20,
            game_db=-5,
            game_muted=False,
        )
        == PROBLEM_GAME_LOUDER
    )
    # Quiet mic: loud game is not a problem.
    quiet = AudioWatchDetector()
    assert (
        quiet.feed(t0, live=True, mic_db=-60, game_db=-5, game_muted=False) is None
    )
    assert (
        quiet.feed(
            t0 + HOLD_SEC + 1, live=True, mic_db=-60, game_db=-5, game_muted=False
        )
        is None
    )
    mute = AudioWatchDetector()
    assert mute.feed(t0, live=True, mic_db=-20, game_db=-10, game_muted=True) is None
    assert (
        mute.feed(
            t0 + HOLD_SEC, live=True, mic_db=-20, game_db=-10, game_muted=True
        )
        == PROBLEM_GAME_INAUDIBLE
    )
    assert (
        mute.feed(
            t0 + HOLD_SEC + 8,
            live=True,
            mic_db=-20,
            game_db=-25,
            game_muted=False,
        )
        is None
    )
    assert (
        mute.feed(
            t0 + HOLD_SEC + 16,
            live=True,
            mic_db=-20,
            game_db=-25,
            game_muted=False,
        )
        == EVENT_RESOLVED
    )

    assert not any(
        (b.callback_data or "") == "menu_other:audio_watch"
        for row in other_menu_inline("ru").inline_keyboard
        for b in row
    )

    beta_mod.load_manifest()
    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "aw.db")
        uid = 88001
        db.upsert_user(uid)
        token = ensure_pair_token(db, uid)
        db.set_audio_watch_enabled(uid, True)
        db.set_audio_watch_dest(uid, "telegram")
        watch = db.get_audio_watch(uid)
        assert watch is not None
        assert watch.pair_hash == hash_pair_token(token)
        assert watch.pair_token == token

        other = other_menu_inline("ru", user_id=uid, db=db)
        assert any(
            (b.callback_data or "") == "menu_other:audio_watch"
            for row in other.inline_keyboard
            for b in row
        )
        new_other = new_sub_other_keyboard("ru", user_id=uid, db=db)
        assert any(
            (b.callback_data or "") == "new_sub_other:audio_watch"
            for row in new_other.inline_keyboard
            for b in row
        )
        assert btn("audio_watch", "ru")

        code, payload = process_audio_watch_event(
            db, token="nope", event="heartbeat"
        )
        assert code == 401
        code, payload = process_audio_watch_event(
            db, token=token, event="heartbeat", status="waiting"
        )
        assert code == 200 and payload.get("deliver") is False
        assert payload.get("lang") in ("en", "ru", "uk", "it", "es")

        stranger = 88002
        db.upsert_user(stranger)
        stoken = ensure_pair_token(db, stranger)
        db.set_audio_watch_enabled(stranger, True)
        code, payload = process_audio_watch_event(
            db, token=stoken, event="game_louder"
        )
        # audio-watch is GA: no beta enrollment required.
        assert code == 200

        code, payload = process_audio_watch_event(
            db, token=token, event="game_louder", status="problem"
        )
        assert code == 200 and payload.get("deliver") is True
        assert payload.get("dest") == "telegram"

        db.set_audio_watch_dest(uid, "chat")
        code, payload = process_audio_watch_event(
            db, token=token, event="game_inaudible"
        )
        assert code == 200 and payload.get("deliver") is True
        assert payload.get("dest") == "telegram"

        from audio_watch import deliver_audio_watch

        app = MagicMock()
        app.bot_data = {"db": db, "twitch": MagicMock()}
        app.bot.send_message = AsyncMock(return_value=MagicMock(message_id=501))
        app.bot.delete_message = AsyncMock()
        ok = asyncio.run(
            deliver_audio_watch(
                app, owner_id=uid, event="game_louder", dest="chat"
            )
        )
        assert ok
        assert db.get_audio_watch_message_ids(uid) == [501]
        app.bot.send_message.assert_awaited()
        send_kw = app.bot.send_message.await_args
        markup = send_kw.kwargs.get("reply_markup")
        if markup is None and len(send_kw.args) >= 3:
            markup = send_kw.args[2]
        assert markup is not None
        watch = db.get_audio_watch(uid)
        assert watch is not None and watch.last_problem == "game_louder"

        ok = asyncio.run(
            deliver_audio_watch(
                app, owner_id=uid, event="resolved", dest="chat"
            )
        )
        assert ok
        watch = db.get_audio_watch(uid)
        assert watch is not None and watch.last_problem == ""
        assert db.get_audio_watch_message_ids(uid) == [501]
        code, payload = process_audio_watch_event(
            db, token=token, event="stream_ended", status="listening"
        )
        assert code == 200 and payload.get("deliver") is True
        ok = asyncio.run(
            deliver_audio_watch(
                app, owner_id=uid, event="stream_ended", dest="telegram"
            )
        )
        assert ok
        app.bot.delete_message.assert_awaited()
        assert db.get_audio_watch_message_ids(uid) == []
        watch = db.get_audio_watch(uid)
        assert watch is not None and watch.last_problem == ""
