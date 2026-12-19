"""DB/premium self-checks: subscriptions, gates, cart, sync, billing helpers."""
import json
from pathlib import Path
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone

from config import SCHEDULE_CHECK_INTERVAL, parse_admin_user_ids
from links import parse_telegram_topic_link, chat_ref_to_id
from twitch import (
    FOLLOWS_SCOPE,
    SCHEDULE_SCOPE,
    WHISPERS_SCOPE,
    TwitchClient,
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
)
from db import (
    AlertHistoryEntry,
    SqliteDatabase,
    WATCH_MAX_FILTERS,
    WatchPrefs,
    alert_type_from_payload,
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



def check_db_premium() -> None:
    CHANNEL = "marfapr"

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "test.db")
        assert not db.user_exists(1)
        db.upsert_user(1)
        assert db.user_exists(1)
        assert db.get_user_locale(1) is None
        db.set_user_locale(1, "en")
        assert db.get_user_locale(1) == "en"
        assert db.get_user_locales([1, 2]) == {1: "en", 2: None}
        assert db.get_user_locales([]) == {}
        db.remember_username(1, "Alice")
        assert db.get_user_id_by_username("alice") == 1
        db.remember_display_name(1, "Иван", "Иванов")
        db.remember_display_name(2, "Иван", "Петров")
        by_full = db.find_users_by_display_name("иван иванов")
        assert [h["user_id"] for h in by_full] == [1]
        by_first = db.find_users_by_display_name("Иван")
        assert {h["user_id"] for h in by_first} == {1, 2}
        # Hidden-forward style: exact display name from Telegram.
        hidden = db.find_users_by_display_name("Иван Петров")
        assert len(hidden) == 1 and hidden[0]["user_id"] == 2
        prefs = WatchPrefs(
            categories=[{"id": "509658", "name": "Just Chatting"}],
            min_viewers=50,
            max_viewers=500,
            language="en",
            tags=["English"],
            exclude_mature=True,
        )
        db.add_watch_filter(1, prefs)
        db.add_watch_filter(
            1,
            WatchPrefs(
                categories=[{"id": "2", "name": "Dota 2"}],
                exclude_mature=True,
            ),
        )
        filters = db.get_watch_filters(1)
        assert len(filters) == 2
        assert db.get_watch_prefs(1) == filters[0].prefs
        assert db.delete_watch_filter(1, filters[0].id)
        assert len(db.get_watch_filters(1)) == 1
        db.clear_watch_prefs(1)
        assert db.get_watch_filters(1) == []
        sub_id = db.add_subscription(
            owner_id=1,
            twitch_username=CHANNEL,
            twitch_user_id="123",
            message_template="hi",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
        )
        stats = db.get_bot_stats()
        assert stats.users == 1
        assert stats.subscriptions_total == 1
        assert stats.subscriptions_enabled == 1
        assert stats.premium_paid == 0
        assert stats.sys_updates == 1
        assert stats.sys_other == 1
        assert stats.sys_promo == 1
        db.set_premium_stars(1, charge_id="c", until_unix=10**12, canceled=False)
        assert db.get_bot_stats().premium_paid == 1
        import premium as prem

        paused_id = db.add_subscription(
            owner_id=1,
            twitch_username="other",
            twitch_user_id="999",
            message_template=tr("import_default_template", "ru"),
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            enabled=False,
        )
        paused = db.get_subscription(paused_id, 1)
        assert paused is not None and paused.enabled is False
        assert "{username}" in paused.message_template
        assert "{game}" in paused.message_template
        assert "https://twitch.tv/{username}" in paused.message_template
        imported, skipped, limited, removed, new_subs, ask0 = import_followed_as_subscriptions(
            db,
            1,
            [
                {"broadcaster_id": "123", "broadcaster_login": CHANNEL},
                {"broadcaster_id": "555", "broadcaster_login": "newbie"},
                {"broadcaster_id": "555", "broadcaster_login": "newbie"},
            ],
            template=tr("import_default_template", "en"),
            limit=25,
        )
        assert imported == 1 and skipped == 1 and limited == 0 and removed == []
        assert ask0 == []
        assert len(new_subs) == 1
        assert new_subs[0].twitch_username == "newbie"
        assert new_subs[0].from_twitch_sync is True
        assert new_subs[0].enabled is False  # import stays paused
        assert new_subs[0].disable_link_preview is True
        assert paused.from_twitch_sync is False
        # Sync path: new follows are enabled
        imported_sync, _, _, _, sync_subs, ask1 = import_followed_as_subscriptions(
            db,
            1,
            [
                {"broadcaster_id": "123", "broadcaster_login": CHANNEL},
                {"broadcaster_id": "777", "broadcaster_login": "synced"},
            ],
            template=tr("import_default_template", "en"),
            limit=25,
            enabled=True,
        )
        assert imported_sync == 1 and len(sync_subs) == 1
        assert ask1 == []
        assert sync_subs[0].twitch_username == "synced"
        assert sync_subs[0].enabled is True
        assert sync_subs[0].from_twitch_sync is True
        assert sync_subs[0].disable_link_preview is True
        # Prune: remove sync-origin "newbie" when follows only keep CHANNEL
        imported2, skipped2, limited2, removed2, _, ask2 = import_followed_as_subscriptions(
            db,
            1,
            [{"broadcaster_id": "123", "broadcaster_login": CHANNEL}],
            template=tr("import_default_template", "en"),
            limit=25,
            prune_missing=True,
        )
        assert imported2 == 0 and skipped2 == 1 and len(removed2) == 2  # newbie + synced
        assert set(removed2) == {"newbie", "synced"}
        # Manual paused "other" (999) is not in follows → ask before delete
        assert any(s["user_id"] == "999" for s in ask2)
        assert db.get_subscription(new_subs[0].id, 1) is None
        assert db.get_subscription(sync_subs[0].id, 1) is None
        assert db.get_subscription(paused_id, 1) is not None  # manual kept until user confirms
        deleted_manual = db.delete_subscriptions_for_twitch_users(1, {"999"})
        assert deleted_manual == 1
        assert db.get_subscription(paused_id, 1) is None
        # Edited sync: prune keeps it and asks
        edited_id = db.add_subscription(
            owner_id=1,
            twitch_username="edited",
            twitch_user_id="666",
            message_template=tr("import_default_template", "en"),
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            enabled=True,
            from_twitch_sync=True,
        )
        assert db.update_subscription(edited_id, 1, message_template="custom {username}")
        edited = db.get_subscription(edited_id, 1)
        assert edited is not None and edited.sync_user_edited is True
        _, _, _, removed_edit, _, ask_edit = import_followed_as_subscriptions(
            db,
            1,
            [{"broadcaster_id": "123", "broadcaster_login": CHANNEL}],
            template=tr("import_default_template", "en"),
            limit=25,
            prune_missing=True,
        )
        assert removed_edit == []
        assert any(s["user_id"] == "666" for s in ask_edit)
        assert db.get_subscription(edited_id, 1) is not None
        db.delete_subscriptions_for_twitch_users(1, {"666"})
        assert db.get_subscription(edited_id, 1) is None
        db.upsert_twitch_sync(
            owner_id=1,
            twitch_user_id="sync-self",
            refresh_token="rtok-self",
            period_days=7,
            next_sync_at="2030-01-01T00:00:00+00:00",
        )
        self_alert_id = db.add_subscription(
            owner_id=1,
            twitch_username="marfapr",
            twitch_user_id="sync-self",
            message_template=tr("import_default_template", "en"),
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            enabled=True,
        )
        _, _, _, _, _, ask_self = import_followed_as_subscriptions(
            db,
            1,
            [{"broadcaster_id": "123", "broadcaster_login": CHANNEL}],
            template=tr("import_default_template", "en"),
            limit=25,
            prune_missing=True,
        )
        assert not any(s["user_id"] == "sync-self" for s in ask_self)
        assert db.get_subscription(self_alert_id, 1) is not None
        db.delete_subscriptions_for_twitch_users(1, {"sync-self"})
        db.delete_twitch_sync(1)
        # Restore a manual paused row for later assertions that expect paused_id
        paused_id = db.add_subscription(
            owner_id=1,
            twitch_username="other",
            twitch_user_id="999",
            message_template=tr("import_default_template", "ru"),
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            enabled=False,
        )
        db.set_user_locale(1, "ru")
        legacy_id = db.add_subscription(
            owner_id=1,
            twitch_username="legacy",
            twitch_user_id="888",
            message_template="Стример {username} вышел в эфир с игрой {game}",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            enabled=True,
            from_twitch_sync=True,
        )
        preview_only_id = db.add_subscription(
            owner_id=1,
            twitch_username="preview",
            twitch_user_id="889",
            message_template=tr("import_default_template", "en"),
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            enabled=True,
            from_twitch_sync=True,
        )
        templates, previews = migrate_import_sync_subscriptions(db)
        assert templates == 1 and previews == 2
        legacy = db.get_subscription(legacy_id, 1)
        preview_only = db.get_subscription(preview_only_id, 1)
        assert legacy is not None and preview_only is not None
        assert legacy.message_template == tr("import_default_template", "ru")
        assert legacy.disable_link_preview is True
        assert preview_only.message_template == tr("import_default_template", "en")
        assert preview_only.disable_link_preview is True
        dry_templates, dry_previews = migrate_import_sync_subscriptions(db, dry_run=True)
        assert dry_templates == 0 and dry_previews == 0
        assert db.enable_all_subscriptions(1) >= 1
        assert db.get_subscription(paused_id, 1).enabled is True
        cap_owner = 88001
        for login in ("c1", "c2", "c3"):
            db.add_subscription(
                owner_id=cap_owner,
                twitch_username=login,
                twitch_user_id=login,
                message_template="t",
                dest_type="dm",
                chat_id=cap_owner,
                thread_id=None,
                enabled=False,
            )
        assert db.count_enabled_subscriptions(cap_owner) == 0
        assert db.enable_all_subscriptions(cap_owner, max_count=2) == 2
        assert db.count_enabled_subscriptions(cap_owner) == 2
        assert db.enable_all_subscriptions(cap_owner, max_count=10) == 1
        assert db.count_enabled_subscriptions(cap_owner) == 3
        db.delete_subscriptions_for_twitch_users(cap_owner, {"c1", "c2", "c3"})
        assert db.get_twitch_sync(1) is None
        db.upsert_twitch_sync(
            owner_id=1,
            twitch_user_id="tw1",
            refresh_token="rtok",
            period_days=7,
            next_sync_at="2020-01-01T00:00:00+00:00",
        )
        # Ciphertext at rest
        with db._conn() as conn:
            raw = conn.execute(
                "SELECT refresh_token FROM twitch_sync WHERE owner_id = 1"
            ).fetchone()["refresh_token"]
        assert str(raw).startswith("enc:v2:")
        assert "rtok" not in str(raw)
        sync = db.get_twitch_sync(1)
        assert sync is not None
        assert sync.period_days == 7
        assert sync.refresh_token == "rtok"
        due = db.get_due_twitch_syncs("2020-01-02T00:00:00+00:00")
        assert len(due) == 1 and due[0].owner_id == 1
        assert due[0].refresh_token == "rtok"
        assert db.has_any_periodic_twitch_sync() is True
        db.set_twitch_sync_needs_reauth(1, True)
        assert db.get_twitch_sync(1).needs_reauth is True
        assert db.get_due_twitch_syncs("2020-01-02T00:00:00+00:00") == []
        assert db.has_any_periodic_twitch_sync() is False
        db.set_twitch_sync_needs_reauth(1, False)
        assert db.get_due_twitch_syncs("2020-01-02T00:00:00+00:00")
        assert db.set_twitch_sync_period(1, 14, "2030-01-01T00:00:00+00:00")
        assert db.get_twitch_sync(1).period_days == 14
        assert db.get_due_twitch_syncs("2020-01-02T00:00:00+00:00") == []
        db.update_twitch_sync_tokens(
            1,
            "rtok2",
            last_sync_at="2026-01-01T00:00:00+00:00",
            next_sync_at="2030-06-01T00:00:00+00:00",
        )
        assert db.get_twitch_sync(1).refresh_token == "rtok2"
        assert db.get_twitch_sync(1).needs_reauth is False
        db.set_twitch_sync_needs_reauth(1, True)
        db.update_twitch_sync_tokens(
            1,
            "rtok3",
            last_sync_at="2026-01-02T00:00:00+00:00",
            next_sync_at="2030-07-01T00:00:00+00:00",
        )
        assert db.get_twitch_sync(1).needs_reauth is False
        assert db.delete_twitch_sync(1) is True
        assert db.get_twitch_sync(1) is None
        assert db.has_any_periodic_twitch_sync() is False
        db.upsert_whisper_alert(
            11,
            enabled=True,
            twitch_user_id="tw-w",
            twitch_login="bob",
            refresh_token="wtok",
            eventsub_id="es-1",
        )
        with db._conn() as conn:
            wraw = conn.execute(
                "SELECT refresh_token FROM whisper_alerts WHERE owner_id = 11"
            ).fetchone()["refresh_token"]
        assert str(wraw).startswith("enc:v2:")
        assert "wtok" not in str(wraw)
        walert = db.get_whisper_alert(11)
        assert walert is not None
        assert walert.enabled is True
        assert walert.refresh_token == "wtok"
        assert walert.twitch_login == "bob"
        found = db.get_whisper_alerts_by_twitch_user_id("tw-w")
        assert len(found) == 1 and found[0].owner_id == 11
        db.set_whisper_alert_enabled(11, False, eventsub_id="")
        assert db.get_whisper_alert(11).enabled is False
        db.upsert_whisper_alert(
            12,
            enabled=True,
            twitch_user_id="tw-w",
            twitch_login="bob",
            refresh_token="wtok2",
            eventsub_id="es-2",
        )
        disabled = db.disable_whisper_alerts_for_twitch_user("tw-w")
        assert 12 in disabled
        assert db.get_whisper_alerts_by_twitch_user_id("tw-w") == []
        now = datetime.now(timezone.utc).isoformat()
        db.upsert_follow_monitor(
            21,
            enabled=True,
            twitch_user_id="tw-fm",
            twitch_login="streamer",
            refresh_token="fmtok",
            next_sync_at=now,
        )
        with db._conn() as conn:
            fraw = conn.execute(
                "SELECT refresh_token FROM follow_monitor WHERE owner_id = 21"
            ).fetchone()["refresh_token"]
        assert str(fraw).startswith("enc:v2:")
        fm = db.get_follow_monitor(21)
        assert fm is not None and fm.enabled and fm.refresh_token == "fmtok"
        db.replace_follow_monitor_followers(
            21,
            [("u1", "alice", "Alice", now), ("u2", "bob", "Bob", now)],
        )
        assert db.count_follow_monitor_followers(21) == 2
        db.add_follow_monitor_events(
            21, [("follow", "u3", "carol", "Carol")], detected_at=now
        )
        assert db.count_follow_monitor_events(21, event_type="follow") == 1
        hits = db.search_follow_monitor(21, "ali")
        assert any(h["login"] == "alice" for h in hits)
        assert db.has_any_enabled_follow_monitor() is True
        db.set_follow_monitor_notify(21, notify_follow=True, notify_unfollow=True)
        db.set_follow_monitor_enabled(21, False)
        fm_off = db.get_follow_monitor(21)
        assert fm_off is not None and fm_off.enabled is False
        # Disable must preserve alert toggles (premium-beta-pause).
        assert fm_off.notify_follow is True and fm_off.notify_unfollow is True
        db.set_follow_monitor_enabled(21, True)
        from oauth_tokens import revoke_twitch_oauth_tokens

        # Settings revoke clears secrets only — history + enabled/notify stay.
        revoke_twitch_oauth_tokens(db, 21)
        fm_rev = db.get_follow_monitor(21)
        assert fm_rev is not None and fm_rev.enabled is True
        assert fm_rev.notify_follow is True and fm_rev.notify_unfollow is True
        assert fm_rev.needs_reauth is True and fm_rev.refresh_token == ""
        assert db.count_follow_monitor_events(21, event_type="follow") == 1
        assert db.count_follow_monitor_followers(21) == 2
        db.fan_out_twitch_oauth_token(
            21,
            twitch_user_id="tw-fm",
            twitch_login="streamer",
            refresh_token="fmtok2",
        )
        fm_rest = db.get_follow_monitor(21)
        assert fm_rest is not None and fm_rest.enabled is True
        assert fm_rest.needs_reauth is False and fm_rest.refresh_token == "fmtok2"
        assert fm_rest.notify_follow is True and fm_rest.notify_unfollow is True
        assert db.count_follow_monitor_events(21, event_type="follow") == 1
        # fan_out upserts users — drop owner 21 so later count_new_users_since stays 1.
        with db._conn() as conn:
            for table in (
                "follow_monitor_events",
                "follow_monitor_followers",
                "follow_monitor",
                "twitch_sync",
                "whisper_alerts",
                "chat_auth",
            ):
                conn.execute(f"DELETE FROM {table} WHERE owner_id = 21")
            conn.execute("DELETE FROM users WHERE user_id = 21")
        from token_crypto import (
            _fernet,
            decrypt_secret,
            encrypt_secret,
            ensure_encrypted,
            is_encrypted_secret,
            try_decrypt_secret,
        )

        enc_v2 = encrypt_secret("secret-token")
        assert enc_v2.startswith("enc:v2:")
        assert is_encrypted_secret(enc_v2)
        assert decrypt_secret(enc_v2) == "secret-token"
        # Legacy Fernet enc:v1: still decrypts; ensure_encrypted rewraps to v2.
        v1_blob = "enc:v1:" + _fernet().encrypt(b"legacy-rt").decode("ascii")
        assert try_decrypt_secret(v1_blob) == "legacy-rt"
        upgraded = ensure_encrypted(v1_blob)
        assert upgraded.startswith("enc:v2:")
        assert decrypt_secret(upgraded) == "legacy-rt"
        assert ensure_encrypted(enc_v2) == enc_v2
        # Undecryptable ciphertext must not raise (would crash sync_twitch_follows).
        assert try_decrypt_secret("enc:v1:gAAAAABnot-a-valid-fernet-token") is None
        assert decrypt_secret("enc:v1:gAAAAABnot-a-valid-fernet-token") == ""
        assert try_decrypt_secret("enc:v2:not-valid-aesgcm-blob") is None
        assert decrypt_secret("enc:v2:not-valid-aesgcm-blob") == ""
        # chat_auth InvalidToken → clear blob (no re-log on next read).
        db.upsert_chat_auth(
            55, twitch_user_id="tw55", twitch_login="u55", refresh_token="ok-rt"
        )
        with db._conn() as conn:
            conn.execute(
                "UPDATE chat_auth SET refresh_token = ? WHERE owner_id = ?",
                ("enc:v1:gAAAAABcorrupt-chat-auth-xxxxx", 55),
            )
        auth55 = db.get_chat_auth(55)
        assert auth55 is not None and auth55.refresh_token == ""
        with db._conn() as conn:
            row55 = conn.execute(
                "SELECT refresh_token FROM chat_auth WHERE owner_id = ?", (55,)
            ).fetchone()
        assert row55["refresh_token"] == ""
        db.delete_chat_auth(55)
        db.upsert_twitch_sync(
            owner_id=99,
            twitch_user_id="tw-bad",
            refresh_token="good-rt",
            period_days=7,
            next_sync_at="2020-01-01T00:00:00+00:00",
        )
        with db._conn() as conn:
            conn.execute(
                "UPDATE twitch_sync SET refresh_token = ? WHERE owner_id = ?",
                ("enc:v1:gAAAAABcorrupt-ciphertext-xxxxx", 99),
            )
        due_bad = [
            r
            for r in db.get_due_twitch_syncs("2020-01-02T00:00:00+00:00")
            if r.owner_id == 99
        ]
        assert len(due_bad) == 1 and due_bad[0].refresh_token == ""
        # Due path clears corrupt blob + marks needs_reauth (no re-log on next poll).
        with db._conn() as conn:
            cleared = conn.execute(
                "SELECT refresh_token, needs_reauth FROM twitch_sync WHERE owner_id = ?",
                (99,),
            ).fetchone()
        assert cleared["refresh_token"] == "" and bool(cleared["needs_reauth"]) is True
        bad = db.get_twitch_sync(99)
        assert bad is not None and bad.needs_reauth is True and bad.refresh_token == ""
        assert db.delete_twitch_sync(99) is True
        # Unified OAuth fan-out + reauth pause/restore.
        db.upsert_user(77)
        db.fan_out_twitch_oauth_token(
            77,
            twitch_user_id="tw77",
            twitch_login="login77",
            refresh_token="fanout-rt",
        )
        sync77 = db.get_twitch_sync(77)
        assert sync77 is not None and sync77.needs_reauth is False
        assert sync77.refresh_token == "fanout-rt" and sync77.period_days == 0
        fm77 = db.get_follow_monitor(77)
        assert fm77 is not None and fm77.enabled is False and fm77.needs_reauth is False
        assert fm77.refresh_token == "fanout-rt"
        assert db.get_chat_auth(77) is not None
        assert db.get_whisper_alert(77) is not None
        assert db.get_premium_twitch_refresh(77) == "fanout-rt"
        # needs_reauth skip: do not call Twitch until user re-OAuths.
        import premium as prem
        from unittest.mock import MagicMock

        db.set_premium_twitch(
            77, active=True, twitch_user_id="tw77", refresh_token="fanout-rt"
        )
        db.set_premium_twitch_needs_reauth(77, True)
        twitch_skip = MagicMock()
        still77, newly77, grace77 = prem.refresh_twitch_premium(db, twitch_skip, 77)
        assert still77 is False and newly77 is False and grace77 is False
        twitch_skip.refresh_user_token.assert_not_called()
        assert db.get_premium_status(77).twitch_active is False
        db.set_premium_twitch_needs_reauth(77, False)
        # Transient Twitch 500: keep premium + allow later retry (no reauth).
        import requests

        db.set_premium_twitch(
            77, active=True, twitch_user_id="tw77", refresh_token="fanout-rt"
        )
        resp500 = requests.Response()
        resp500.status_code = 500
        twitch_500 = MagicMock()
        twitch_500.refresh_user_token.side_effect = requests.HTTPError(
            "500 Server Error", response=resp500
        )
        still_t, newly_t, grace_t = prem.refresh_twitch_premium(db, twitch_500, 77)
        assert still_t is True and newly_t is False and grace_t is False
        assert db.get_premium_status(77).twitch_active is True
        assert db.get_premium_twitch_needs_reauth(77) is False
        # Invalid refresh token (400): disable + mark reauth once.
        resp400 = requests.Response()
        resp400.status_code = 400
        twitch_400 = MagicMock()
        twitch_400.refresh_user_token.side_effect = requests.HTTPError(
            "400 Client Error", response=resp400
        )
        still_b, newly_b, grace_b = prem.refresh_twitch_premium(db, twitch_400, 77)
        assert still_b is False and newly_b is True and grace_b is False
        assert db.get_premium_status(77).twitch_active is False
        assert db.get_premium_twitch_needs_reauth(77) is True
        db.set_premium_twitch_needs_reauth(77, False)
        # Lost Helix sub: 24h grace keeps Premium; second loss does not re-enter.
        db.set_premium_twitch(
            77, active=True, twitch_user_id="tw77", refresh_token="fanout-rt"
        )
        twitch_nosub = MagicMock()
        twitch_nosub.refresh_user_token.return_value = {
            "access_token": "acc",
            "refresh_token": "fanout-rt",
        }
        twitch_nosub.check_user_subscription.return_value = False
        still_g, newly_g, grace_g = prem.refresh_twitch_premium(
            db, twitch_nosub, 77, broadcaster_id="b1"
        )
        assert still_g is True and newly_g is False and grace_g is True
        assert db.get_premium_status(77).twitch_active is True
        assert db.get_premium_twitch_grace_until(77) > int(time.time())
        still_g2, newly_g2, grace_g2 = prem.refresh_twitch_premium(
            db, twitch_nosub, 77, broadcaster_id="b1"
        )
        assert still_g2 is True and newly_g2 is False and grace_g2 is False
        # Grace expired → Premium off.
        db.set_premium_twitch_grace_until(77, int(time.time()) - 10)
        still_gx, newly_gx, grace_gx = prem.refresh_twitch_premium(
            db, twitch_nosub, 77, broadcaster_id="b1"
        )
        assert still_gx is False and newly_gx is False and grace_gx is False
        assert db.get_premium_status(77).twitch_active is False
        assert db.get_premium_twitch_grace_until(77) == 0
        # Stars: remind 24h before; grace 24h after expiry; pay clears grace.
        now = int(time.time())
        db.set_premium_stars(
            77, charge_id="stx77", until_unix=now + 3600, canceled=False
        )
        remind = prem.claim_stars_pay_reminders(db, now=now)
        assert (77, now + 3600) in remind
        assert db.get_premium_stars_pay_reminded_until(77) == now + 3600
        assert prem.claim_stars_pay_reminders(db, now=now) == []
        # Year plan: kind from purchase; remind carries stars_plan_kind; extend stacks.
        db.record_premium_purchase(
            user_id=77,
            charge_id="sty77",
            kind="year",
            stars=500,
            until_unix=now + 86400,
        )
        db.set_premium_stars(
            77, charge_id="sty77", until_unix=now + 86400, canceled=True
        )
        db.set_premium_stars_pay_reminded_until(77, 0)
        assert prem.stars_plan_kind(db, 77) == "year"
        assert prem.stars_year_extend_until(db, 77, now=now) == now + 86400 + prem.year_seconds()
        year_rems = prem.claim_pay_reminders(db, now=now)
        year_star = next(
            (r for r in year_rems if r.kind == "stars" and r.user_id == 77), None
        )
        assert year_star is not None and year_star.stars_plan_kind == "year"
        # À-la-carte + channel pay reminders; canceled features get invoice_feature_ids.
        db.set_premium_stars(
            77, charge_id="", until_unix=0, canceled=True, touch_paid_at=False
        )
        feat_until = now + 7200
        prem.apply_features_payment(
            db,
            77,
            feature_ids=["alert_types"],
            charge_id="stx_feat_rem",
            until_unix=feat_until,
            stars_paid=20,
        )
        db.set_premium_feature_canceled(77, "alert_types")
        db.upsert_premium_channel(
            twitch_user_id="ch77",
            twitch_login="ch77",
            display_name="ch77",
            owner_telegram_id=77,
            charge_id="stx_ch_rem",
            until_unix=feat_until,
            canceled=True,
        )
        all_rem = prem.claim_pay_reminders(db, now=now)
        kinds = {r.kind for r in all_rem if r.user_id == 77}
        assert "feat" in kinds and "channel" in kinds
        feat_rem = next(r for r in all_rem if r.kind == "feat" and r.user_id == 77)
        assert feat_rem.invoice_feature_ids == ("alert_types",)
        assert feat_rem.until_unix == feat_until
        assert prem.claim_pay_reminders(db, now=now) == []
        db.clear_premium_feature(77, "alert_types")
        db.delete_premium_channel_by_charge("stx_ch_rem")
        db.set_premium_stars(
            77, charge_id="stx77", until_unix=now - 5, canceled=False, touch_paid_at=False
        )
        newly_sg = prem.process_stars_expiry_grace(db, now=now)
        assert 77 in newly_sg
        st77s = prem.get_status(db, 77)
        assert st77s.stars_active and st77s.in_stars_grace
        assert db.get_premium_stars_grace_until(77) > now
        assert prem.process_stars_expiry_grace(db, now=now) == []
        from premium_handlers import _blocks_plan_purchase

        assert _blocks_plan_purchase(db, 77) is False
        db.set_premium_stars_grace_until(77, now - 10)
        assert prem.process_stars_expiry_grace(db, now=now) == []
        st77x = prem.get_status(db, 77)
        assert not st77x.stars_active and st77x.stars_until == 0
        assert db.get_premium_stars_grace_until(77) == 0
        prem.apply_stars_payment(
            db, 77, charge_id="stx77b", until_unix=now + 10**6
        )
        assert db.get_premium_stars_grace_until(77) == 0
        assert db.get_premium_stars_pay_reminded_until(77) == 0
        db.set_premium_stars(
            77, charge_id="", until_unix=0, canceled=True, touch_paid_at=False
        )
        db.upsert_twitch_sync(
            owner_id=77,
            twitch_user_id="tw77",
            refresh_token="fanout-rt",
            period_days=7,
            next_sync_at="2099-01-01T00:00:00+00:00",
        )
        sub_sync = db.add_subscription(
            owner_id=77,
            twitch_username="syncA",
            twitch_user_id="tw-sync-a",
            message_template="hi",
            dest_type="dm",
            chat_id=77,
            thread_id=None,
            enabled=True,
            from_twitch_sync=True,
        )
        sub_manual = db.add_subscription(
            owner_id=77,
            twitch_username="manA",
            twitch_user_id="tw-man-a",
            message_template="hi",
            dest_type="dm",
            chat_id=77,
            thread_id=None,
            enabled=True,
            from_twitch_sync=False,
        )
        paused_n, _ = db.pause_for_twitch_reauth(77)
        assert paused_n == 1
        assert db.get_subscription(sub_sync, 77).enabled is False
        assert db.get_subscription(sub_sync, 77).paused_for_reauth is True
        assert db.get_subscription(sub_manual, 77).enabled is True
        db.mark_twitch_stores_needs_reauth(77)
        assert db.get_twitch_sync(77).needs_reauth is True
        assert db.get_follow_monitor(77).needs_reauth is True
        db.fan_out_twitch_oauth_token(
            77,
            twitch_user_id="tw77",
            twitch_login="login77",
            refresh_token="fanout-rt2",
        )
        assert db.get_twitch_sync(77).needs_reauth is False
        assert db.get_twitch_sync(77).period_days == 7
        assert db.get_twitch_reauth_notified_at(77) is None
        for s in db.list_subscriptions_paused_for_reauth(77):
            db.clear_subscription_paused_for_reauth(s.id, 77, enabled=True)
        assert db.get_subscription(sub_sync, 77).enabled is True
        assert db.get_subscription(sub_sync, 77).paused_for_reauth is False
        with db._conn() as conn:
            for table in (
                "subscriptions",
                "twitch_sync",
                "follow_monitor",
                "whisper_alerts",
                "chat_auth",
            ):
                conn.execute(f"DELETE FROM {table} WHERE owner_id = 77")
            conn.execute("DELETE FROM users WHERE user_id = 77")
        from handlers.background_jobs import ensure_repeating_job
        import inspect

        src = inspect.getsource(ensure_repeating_job)
        assert "coalesce" in src and "misfire_grace_time" in src
        from handlers import notifications as notif_mod

        notif_src = Path(notif_mod.__file__).read_text(encoding="utf-8")
        assert "def schedule_alert_run_once" in notif_src
        assert notif_src.count("schedule_alert_run_once(") >= 6
        # Alert delays keep their own funnel into the shared leader scheduler.
        assert notif_src.count("job_queue.run_once(") == 0
        assert notif_src.count("run_leader_once(") == 1
        assert "def restore_pending_alert_jobs" in notif_src
        assert "pending_alert_jobs" in Path("db/sqlite.py").read_text(encoding="utf-8")
        assert "restore_pending_alert_jobs" in Path("bot.py").read_text(encoding="utf-8")
        bc = Path("handlers/broadcast.py").read_text(encoding="utf-8")
        assert "def _broadcast_run_once" in bc
        assert bc.count("job_queue.run_once(") == 0
        assert bc.count("run_leader_once(") == 1  # only inside _broadcast_run_once
        assert "misfire_grace_time" in bc
        # send-now vs TZ-wave race: poll skips full blast; send skips prior deliveries
        _poll = bc.split("async def process_scheduled_broadcasts", 1)[1].split(
            "async def ", 1
        )[0]
        assert "sending_broadcasts" in _poll or "sending_full" in _poll
        # Long DM loops must not await on the JobQueue tick (starves new broadcasts).
        assert "def _kick_broadcast_wave" in bc
        assert "_kick_broadcast_wave" in _poll
        assert "await _run_broadcast_offset_wave" not in _poll
        assert "await _send_admin_broadcast" not in _poll
        _run_job = bc.split("async def _run_scheduled_broadcast", 1)[1].split(
            "async def ", 1
        )[0]
        assert "_kick_broadcast_wave" in _run_job
        assert "_kick_broadcast_full" in _run_job
        assert "await _run_broadcast_offset_wave" not in _run_job
        assert "await _send_admin_broadcast" not in _run_job
        assert "finalize_empty" in _run_job or "finalize_empty" in _poll
        _send = bc.split("async def _send_admin_broadcast", 1)[1].split(
            "async def ", 1
        )[0]
        assert "get_broadcast_deliveries" in _send
        assert "already" in _send
        # Inline «main menu» restores reply keyboard; pulse+delete loses it on Android.
        assert "_pulse_reply_keyboard" not in _send
        assert "broadcast_footer" in _send
        assert 'callback_data="dm_menu"' in Path("i18n.py").read_text(encoding="utf-8")
        assert stats.sys_availability == 1
        assert stats.blocked_users == 0
        assert db.update_subscription(sub_id, 1, message_template="bye")
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.message_template == "bye"
        assert sub.delay_minutes == 0
        assert db.update_subscription(sub_id, 1, delay_minutes=10)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.delay_minutes == 10
        assert db.update_subscription(sub_id, 1, suppress_repeat_minutes=30)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.suppress_repeat_minutes == 30
        assert sub.schedule_reminder_minutes == 0
        assert sub.schedule_reminder_configured is False
        assert db.update_subscription(sub_id, 1, schedule_reminder_minutes=15)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.schedule_reminder_minutes == 15
        assert sub.schedule_reminder_configured is False
        assert db.update_subscription(
            sub_id, 1, schedule_reminder_configured=True, schedule_reminder_minutes=15
        )
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.schedule_reminder_configured is True
        assert db.update_subscription(sub_id, 1, schedule_reminder_minutes=0)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.schedule_reminder_minutes == 0
        assert sub.schedule_reminder_configured is True
        assert sub.last_schedule_reminder_segment_id is None
        db.set_last_schedule_reminder_segment(sub_id, "seg-abc")
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.last_schedule_reminder_segment_id == "seg-abc"
        assert db.get_unique_schedule_reminder_twitch_ids() == []
        assert db.update_subscription(sub_id, 1, schedule_reminder_minutes=10)
        assert db.get_unique_schedule_reminder_twitch_ids() == [sub.twitch_user_id]
        assert db.update_subscription(sub_id, 1, schedule_reminder_minutes=0)
        assert db.get_unique_schedule_reminder_twitch_ids() == []
        assert db.update_subscription(
            sub_id,
            1,
            notify_on_schedule_cancel=True,
            schedule_cancel_template="cancelled {date}",
        )
        assert db.get_unique_schedule_reminder_twitch_ids() == [sub.twitch_user_id]
        assert db.update_subscription(
            sub_id,
            1,
            notify_on_schedule_cancel=False,
            schedule_cancel_template="",
            schedule_reminder_minutes=10,
        )
        assert db.get_unique_schedule_reminder_twitch_ids() == [sub.twitch_user_id]
        assert sub.notify_on_live is True
        assert sub.notify_on_end is False
        assert getattr(sub, "from_watch_suggest", False) is False
        cw_prefs = WatchPrefs(
            categories=[{"id": "509658", "name": "Just Chatting"}],
            min_viewers=0,
            max_viewers=None,
            language=None,
            tags=[],
            exclude_mature=True,
        )
        cw_raw = dump_category_watch_prefs(cw_prefs)
        assert parse_category_watch_prefs(cw_raw) == cw_prefs
        watch_sid = db.add_subscription(
            owner_id=1,
            twitch_username=watch_filter_auto_name(cw_prefs),
            twitch_user_id="cw:1:abcd",
            message_template="hi",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            from_watch_suggest=True,
            category_watch_prefs=cw_raw,
            notify_on_live=True,
        )
        watch_sub = db.get_subscription(watch_sid, 1)
        assert watch_sub is not None
        assert watch_sub.from_watch_suggest is True
        assert is_category_watch_sub(watch_sub)
        assert alert_type_from_payload(
            {"category_watch_prefs": cw_raw, "notify_on_live": True}
        ) == "game"
        assert "cw:1:abcd" not in db.get_unique_twitch_user_ids()
        assert any(s.id == watch_sid for s in db.get_enabled_category_watch_subscriptions())
        db.set_category_watch_live_state(watch_sid, ["9"], primed=True)
        assert db.get_subscription(watch_sid, 1).category_watch_primed is True
        cw_prefs.exclude_mature = False
        cw_prefs.tags = ["fps"]
        assert db.update_subscription(
            watch_sid, 1, category_watch_prefs=dump_category_watch_prefs(cw_prefs)
        )
        updated_cw = parse_category_watch_prefs(
            db.get_subscription(watch_sid, 1).category_watch_prefs
        )
        assert updated_cw is not None
        assert updated_cw.exclude_mature is False
        assert updated_cw.tags == ["fps"]
        assert db.delete_subscription(watch_sid, 1)
        assert db.update_subscription(sub_id, 1, notify_on_live=False)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.notify_on_live is False
        assert sub.twitch_user_id not in db.get_unique_twitch_user_ids()
        assert db.update_subscription(sub_id, 1, notify_on_end=True)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.notify_on_end is True
        assert sub.twitch_user_id in db.get_unique_twitch_user_ids()
        assert db.update_subscription(sub_id, 1, notify_on_end=False, notify_on_live=True)
        assert sub.twitch_user_id in db.get_unique_twitch_user_ids()
        end_id = db.add_subscription(
            owner_id=1,
            twitch_username="ender",
            twitch_user_id="end-uid",
            message_template="ended {username}",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            notify_on_live=False,
            notify_on_end=True,
        )
        end_sub = db.get_subscription(end_id, 1)
        assert end_sub is not None
        assert end_sub.notify_on_end is True
        assert end_sub.notify_on_live is False
        assert "end-uid" in db.get_unique_twitch_user_ids()
        cat_id = db.add_subscription(
            owner_id=1,
            twitch_username="changer",
            twitch_user_id="cat-uid",
            message_template="now {game}",
            dest_type="channel",
            chat_id=-100,
            thread_id=None,
            notify_on_live=False,
            notify_on_end=False,
            notify_on_category_change=True,
            delete_other_alerts=True,
        )
        cat_sub = db.get_subscription(cat_id, 1)
        assert cat_sub is not None
        assert cat_sub.notify_on_category_change is True
        assert cat_sub.notify_on_live is False
        assert cat_sub.delete_other_alerts is True
        assert "cat-uid" in db.get_unique_twitch_user_ids()
        assert db.update_subscription(cat_id, 1, notify_on_category_change=False)
        cat_sub = db.get_subscription(cat_id, 1)
        assert cat_sub is not None
        assert cat_sub.notify_on_category_change is False
        assert "cat-uid" not in db.get_unique_twitch_user_ids()
        demo_id = db.add_subscription(
            owner_id=1,
            twitch_username="demochan",
            twitch_user_id="demo-uid",
            message_template="demo {username}",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            notify_on_live=True,
            is_demo=True,
        )
        demo_sub = db.get_subscription(demo_id, 1)
        assert demo_sub is not None
        assert demo_sub.is_demo is True
        assert db.count_enabled_subscriptions(1, demo=True) >= 1
        assert db.delete_demo_subscriptions(1) >= 1
        assert db.get_subscription(demo_id, 1) is None
        demo_id2 = db.add_subscription(
            owner_id=1,
            twitch_username="demochan2",
            twitch_user_id="demo-uid-2",
            message_template="demo2",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            notify_on_live=True,
            is_demo=True,
        )
        cart_demo = db.add_subscription(
            owner_id=1,
            twitch_username="demochan-cart",
            twitch_user_id="demo-uid-cart",
            message_template="democart",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            notify_on_live=True,
            is_demo=True,
        )
        db.add_alert_history(
            1,
            subscription_id=demo_id2,
            twitch_username="demochan2",
            alert_type="live",
        )
        db.delete_subscription(cart_demo, 1, to_cart=True)
        assert db.list_deleted_subscriptions(1, days=30, is_demo=True, limit=10)
        db.set_global_ignore_keywords(1, "keep-me")
        import demo_mode as dm

        dm.capture_user_state(db, 1)
        dm.activate(1)
        db.set_global_ignore_keywords(1, "demo-only")
        db.delete_demo_subscriptions(1)
        dm.restore_user_state(db, 1)
        dm.deactivate(1)
        assert db.get_global_ignore_keywords(1) == "keep-me"
        assert db.get_subscription(demo_id2, 1) is None
        assert not db.list_deleted_subscriptions(1, days=30, is_demo=True, limit=10)
        hist = db.list_alert_history(1, limit=50)
        assert all(h.subscription_id != demo_id2 for h in hist)
        from premium import can_enable_more

        dm.activate(1)
        assert can_enable_more(db, 1) is True
        dm.deactivate(1)
        db.set_global_ignore_keywords(1, "")
        assert sub.notify_delete_fail is False
        assert db.update_subscription(sub_id, 1, notify_delete_fail=True)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.notify_delete_fail is True
        assert sub.ignore_keywords == ""
        assert sub.use_global_ignore is False
        assert db.update_subscription(sub_id, 1, ignore_keywords="foo, bar")
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.ignore_keywords == "foo, bar"
        assert db.update_subscription(sub_id, 1, use_global_ignore=True)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.use_global_ignore is True
        assert db.update_subscription(sub_id, 1, use_global_ignore=False)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.use_global_ignore is False
        assert db.get_global_ignore_keywords(1) == ""
        db.set_global_ignore_keywords(1, "irl, chatting")
        assert db.get_global_ignore_keywords(1) == "irl, chatting"
        db.set_global_ignore_keywords(1, "")
        assert db.get_global_ignore_keywords(1) == ""
        assert db.get_global_ignore_igdb(1) == []
        db.set_global_ignore_igdb(
            1,
            [
                {"kind": "genre", "id": 5, "name": "Shooter"},
                {"kind": "publisher", "id": 9, "name": "Valve"},
            ],
        )
        igdb = db.get_global_ignore_igdb(1)
        assert len(igdb) == 2
        assert igdb[0]["kind"] == "genre" and igdb[0]["id"] == 5
        db.set_global_ignore_igdb(1, [])
        assert db.get_global_ignore_igdb(1) == []
        assert db.mark_template_typo_notice_sent(1) is True
        assert db.mark_template_typo_notice_sent(1) is False
        assert sub.image_file_id is None
        assert sub.image_position == ""
        assert db.update_subscription(
            sub_id, 1, image_file_id="AgAC_test_file", image_position="before"
        )
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.image_file_id == "AgAC_test_file"
        assert sub.image_position == "before"
        assert db.update_subscription(sub_id, 1, image_file_id=None, image_position="")
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.image_file_id is None
        assert sub.image_position == ""
        assert db.count_new_users_since(datetime.now(timezone.utc) - timedelta(days=1)) == 1
        assert db.count_new_users_since(datetime.now(timezone.utc) + timedelta(days=1)) == 0
        assert (
            db.count_new_users_between(
                datetime.now(timezone.utc) - timedelta(days=1),
                datetime.now(timezone.utc) + timedelta(days=1),
            )
            == 1
        )
        assert (
            db.count_new_users_between(
                datetime.now(timezone.utc) + timedelta(days=1),
                datetime.now(timezone.utc) + timedelta(days=2),
            )
            == 0
        )
        db.set_notify_cooldown(sub_id, 5)
        sub = db.get_subscription(sub_id, 1)
        assert sub is not None
        assert sub.notify_cooldown_until is not None
        from db import is_on_notify_cooldown
        from types import SimpleNamespace

        import premium as prem

        assert is_on_notify_cooldown(sub)
        assert prem.DEMO_SUPPRESS_REPEAT_MINUTES == 180
        # Manual marfapr: no forced mute.
        assert (
            prem.suppress_repeat_minutes_for_create(
                twitch_username=prem.twitch_channel_login(), requested=0
            )
            == 0
        )
        assert (
            prem.suppress_repeat_minutes_for_create(
                twitch_username="someoneelse", is_demo=True, requested=0
            )
            == 180
        )
        assert (
            prem.suppress_repeat_minutes_for_create(
                twitch_username="someoneelse", requested=45
            )
            == 45
        )
        # Manual marfapr with stored 0: cooldown flag ignored.
        marfa_manual = SimpleNamespace(
            twitch_username=prem.twitch_channel_login(),
            is_demo=False,
            suppress_repeat_minutes=0,
            notify_cooldown_until=sub.notify_cooldown_until,
        )
        assert prem.effective_suppress_repeat_minutes(marfa_manual) == 0
        assert not is_on_notify_cooldown(marfa_manual)  # type: ignore[arg-type]
        demo_cd = SimpleNamespace(
            twitch_username="other",
            is_demo=True,
            suppress_repeat_minutes=0,
            notify_cooldown_until=sub.notify_cooldown_until,
        )
        assert prem.effective_suppress_repeat_minutes(demo_cd) == 180
        assert is_on_notify_cooldown(demo_cd)  # type: ignore[arg-type]
        assert db.get_receive_bot_updates(1) is True
        db.set_receive_bot_updates(1, False)
        assert db.get_receive_bot_updates(1) is False
        assert 1 not in db.get_bot_update_recipients()
        assert db.get_receive_availability_updates(1) is True
        db.set_receive_availability_updates(1, False)
        assert db.get_receive_availability_updates(1) is False
        assert 1 not in db.get_availability_recipients()
        assert db.get_receive_other_updates(1) is True
        db.set_receive_other_updates(1, False)
        assert db.get_receive_other_updates(1) is False
        assert 1 not in db.get_other_recipients()
        assert db.get_receive_promo_updates(1) is True
        db.set_receive_promo_updates(1, False)
        assert db.get_receive_promo_updates(1) is False
        assert 1 not in db.get_promo_recipients()
        assert db.get_receive_sync_updates(1) is True
        db.set_receive_sync_updates(1, False)
        assert db.get_receive_sync_updates(1) is False
        db.set_receive_sync_updates(1, True)
        assert db.get_receive_beta_updates(1) is False
        db.set_receive_beta_updates(1, True)
        assert db.get_receive_beta_updates(1) is True
        assert 1 in db.get_beta_update_recipients()
        db.set_receive_beta_updates(1, False)
        assert 1 not in db.get_beta_update_recipients()
        db.set_receive_bot_updates(1, True)
        db.set_receive_availability_updates(1, True)
        db.set_receive_other_updates(1, True)
        db.set_receive_promo_updates(1, True)
        halloween = db.get_premium_promo_code("Halloween")
        assert halloween is not None
        assert halloween.discount_percent == 31
        assert "life" in halloween.excluded_kinds
        assert "gift_life" in halloween.excluded_kinds
        assert not prem.promo_applies_to_kind(halloween, "life")
        assert prem.promo_applies_to_kind(halloween, "month")
        promo_1111 = db.get_premium_promo_code("1111")
        assert promo_1111 is not None
        assert promo_1111.discount_percent == 11
        assert "life" in promo_1111.excluded_kinds
        assert "gift_life" in promo_1111.excluded_kinds
        assert not prem.promo_applies_to_kind(promo_1111, "life")
        assert prem.promo_applies_to_kind(promo_1111, "month")
        assert prem.apply_stars_discount(100, 11) == 89
        # Pin now inside the promo window so wall-clock expiry does not mask
        # kind_blocked / used / ok reasons.
        promo_now = int(halloween.valid_from) + 1
        blocked, blocked_reason = prem.validate_promo_for_user(
            db, 2, "Halloween", kind="life", now=promo_now
        )
        assert blocked is None and blocked_reason == "kind_blocked"
        assert not db.has_premium_promo_redemption("halloween", 1)
        assert db.redeem_premium_promo("Halloween", 1, charge_id="c1")
        assert db.has_premium_promo_redemption("halloween", 1)
        assert not db.redeem_premium_promo("Halloween", 1, charge_id="c2")
        ok_promo, reason = prem.validate_promo_for_user(
            db, 1, "Halloween", now=promo_now
        )
        assert ok_promo is None and reason == "used"
        ok2, reason2 = prem.validate_promo_for_user(
            db, 2, "Halloween", now=promo_now
        )
        assert ok2 is not None and reason2 == "ok"
        assert prem.apply_stars_discount(100, 31) == 69
        assert db.get_notifications_paused_until(1) == 0
        pause_until = int(
            (datetime.now(timezone.utc) + timedelta(days=3)).timestamp()
        )
        db.set_notifications_paused_until(1, pause_until)
        assert db.get_notifications_paused_until(1) == pause_until
        db.set_notifications_paused_until(1, 0)
        assert db.get_notifications_paused_until(1) == 0
        db.set_bot_blocked(1, True)
        assert db.is_bot_blocked(1) is True
        blocked_at = db.get_bot_blocked_at(1)
        assert blocked_at is not None
        db.set_bot_blocked(1, True)
        assert db.get_bot_blocked_at(1) == blocked_at
        assert 1 not in db.get_bot_update_recipients()
        assert 1 not in db.get_availability_recipients()
        assert 1 not in db.get_other_recipients()
        assert 1 not in db.get_promo_recipients()
        blocked_stats = db.get_bot_stats()
        assert blocked_stats.blocked_users == 1
        assert blocked_stats.users == 0
        assert blocked_stats.notify_users == 0
        assert blocked_stats.subscriptions_total == 0
        assert blocked_stats.subscriptions_enabled == 0
        assert blocked_stats.unique_owners == 0
        assert blocked_stats.unique_twitch_channels == 0
        assert blocked_stats.sys_updates == 0
        assert blocked_stats.sys_availability == 0
        assert blocked_stats.sys_other == 0
        assert blocked_stats.sys_promo == 0
        assert db.is_chat_unreachable(-1001980871389) is False
        db.set_chat_unreachable(-1001980871389, True)
        assert db.is_chat_unreachable(-1001980871389) is True
        db.set_chat_unreachable(-1001980871389, False)
        assert db.is_chat_unreachable(-1001980871389) is False
        ch = -100555
        sid_a = db.add_subscription(
            1, "a", "a", "t", "channel", ch, None, enabled=True
        )
        sid_b = db.add_subscription(
            1, "b", "b", "t", "channel", ch, None, enabled=True
        )
        assert db.pause_delivery_for_chat(ch) == 2
        assert db.get_subscription(sid_a, 1).enabled is False
        assert db.get_subscription(sid_a, 1).delivery_paused is True
        assert db.get_subscription(sid_b, 1).delivery_paused is True
        assert db.get_enabled_subscriptions_by_chat_id(ch) == []
        db.clear_delivery_paused(sid_a, enabled=True)
        assert db.get_subscription(sid_a, 1).enabled is True
        assert db.get_subscription(sid_a, 1).delivery_paused is False
        by_chat = db.get_enabled_subscriptions_by_chat_id(ch)
        assert len(by_chat) == 1 and by_chat[0].id == sid_a
        db.clear_delivery_paused(sid_b, enabled=False)
        assert db.get_subscription(sid_b, 1).enabled is False
        assert db.get_subscription(sid_b, 1).delivery_paused is False
        db.upsert_user(1)
        assert db.is_bot_blocked(1) is False
        restored = db.get_bot_stats()
        assert restored.users == 1
        assert restored.subscriptions_total == 8
        assert restored.blocked_users == 0
        bid = db.add_scheduled_broadcast(
            "bot_update", "hello", "2099-01-01T00:00:00+00:00", 1
        )
        unsent = db.get_unsent_scheduled_broadcasts()
        assert any(b.id == bid for b in unsent)
        item = db.get_scheduled_broadcast(bid)
        assert item is not None
        assert item.text == "hello"
        assert item.recipient_ids == ""
        bid_ids = db.add_scheduled_broadcast(
            "other", "hi", "2099-01-01T00:00:00+00:00", 1, recipient_ids="11,22"
        )
        item_ids = db.get_scheduled_broadcast(bid_ids)
        assert item_ids is not None and item_ids.recipient_ids == "11,22"
        bid_pin = db.add_scheduled_broadcast(
            "max",
            "pin me",
            "2099-01-01T00:00:00+00:00",
            1,
            pin_message=True,
        )
        item_pin = db.get_scheduled_broadcast(bid_pin)
        assert item_pin is not None and item_pin.pin_message is True
        assert db.update_scheduled_broadcast(bid_pin, pin_message=False)
        item_pin = db.get_scheduled_broadcast(bid_pin)
        assert item_pin is not None and item_pin.pin_message is False
        assert db.delete_scheduled_broadcast(bid_pin)
        assert _parse_broadcast_recipient_ids("11, 22, x, 22") == [11, 22]
        assert db.delete_scheduled_broadcast(bid_ids)
        assert db.update_scheduled_broadcast(bid, text="updated")
        item = db.get_scheduled_broadcast(bid)
        assert item is not None
        assert item.text == "updated"
        assert db.delete_scheduled_broadcast(bid)
        assert db.get_scheduled_broadcast(bid) is None
        bid2 = db.add_scheduled_broadcast(
            "bot_update", "bye", "2099-01-01T00:00:00+00:00", 1
        )
        db.mark_scheduled_broadcast_sent(bid2)
        assert db.get_scheduled_broadcast(bid2) is None
        sent_items = db.get_sent_broadcasts(retention_days=30)
        assert any(b.id == bid2 for b in sent_items)
        up, down = db.get_broadcast_feedback_counts(bid2)
        assert up == 0 and down == 0
        assert db.set_broadcast_feedback(bid2, 1, 1) is True
        assert db.set_broadcast_feedback(bid2, 2, -1) is True
        assert db.get_broadcast_feedback_vote(bid2, 1) == 1
        assert db.get_broadcast_feedback_counts(bid2) == (1, 1)
        db.clear_broadcast_feedback(bid2, 1)
        assert db.get_broadcast_feedback_vote(bid2, 1) is None
        assert db.get_broadcast_feedback_counts(bid2) == (0, 1)
        # Purged / missing broadcast: no FK crash; write is a no-op.
        assert db.set_broadcast_feedback(9_999_999, 1, 1) is False
        assert db.get_broadcast_feedback_vote(9_999_999, 1) is None
        db.add_broadcast_delivery(bid2, 1, 100)
        assert db.get_broadcast_deliveries(bid2) == [(1, 100)]
        with db._conn() as conn:
            left = conn.execute(
                "SELECT COUNT(*) AS c FROM scheduled_broadcasts WHERE id = ?",
                (bid2,),
            ).fetchone()["c"]
        assert left == 1

        from datetime import date
        from handlers.broadcast import (
            _broadcast_waves,
            _default_broadcast_utc_offset,
            _schedule_wall_clock,
            _utc_due_for_offset,
        )

        assert _default_broadcast_utc_offset() == 180
        day, hour, minute = _schedule_wall_clock("2026-08-26T09:00:00+00:00")
        assert day == date(2026, 8, 26) and hour == 12 and minute == 0
        due_msk = _utc_due_for_offset(day, hour, minute, 180)
        due_ny = _utc_due_for_offset(day, hour, minute, -300)
        assert due_ny > due_msk

        db.upsert_user(701)
        db.upsert_user(702)
        db.set_schedule_utc_offset_minutes(702, -300)
        bid_tz = db.add_scheduled_broadcast(
            "other", "tz", "2026-08-26T09:00:00+00:00", 1, recipient_ids="701,702"
        )
        item_tz = db.get_scheduled_broadcast(bid_tz)
        assert item_tz is not None
        waves = _broadcast_waves(db, item_tz)
        assert len(waves) == 2
        offsets = {off for off, _ in waves}
        assert offsets == {180, -300}
        db.record_broadcast_offset_sent(bid_tz, 180, 1)
        assert 180 in db.get_broadcast_sent_offsets(bid_tz)
        assert db.get_broadcast_sent_count(bid_tz) == 1
        db.record_broadcast_offset_sent(bid_tz, -300, 1)
        assert offsets.issubset(db.get_broadcast_sent_offsets(bid_tz))
        assert db.get_broadcast_sent_count(bid_tz) == 2
        db.reset_broadcast_send_progress(bid_tz)
        assert db.get_broadcast_sent_offsets(bid_tz) == set()
        assert db.get_broadcast_sent_count(bid_tz) == 0
        assert db.delete_scheduled_broadcast(bid_tz)

        # Empty audience → waves=[] → poll finalizes (mark sent) instead of sticking.
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import handlers.broadcast as broadcast_mod

        db.upsert_user(909001)
        db.set_bot_blocked(909001, True)
        bid_empty = db.add_scheduled_broadcast(
            "other",
            "nobody",
            "2020-01-01T00:00:00+00:00",
            1,
            recipient_ids="909001",
        )
        item_empty = db.get_scheduled_broadcast(bid_empty)
        assert item_empty is not None
        assert _broadcast_waves(db, item_empty) == []
        app_empty = SimpleNamespace(
            bot_data={
                "db": db,
                "sending_broadcasts": set(),
                "sending_broadcast_waves": set(),
            },
            create_task=lambda *a, **k: None,
        )
        ctx_empty = SimpleNamespace(application=app_empty, bot=AsyncMock())
        reported: list[tuple[int, int, int]] = []

        async def _report(ctx, created_by, *, sent, total):
            reported.append((created_by, sent, total))

        with patch.object(broadcast_mod, "_report_broadcast_done", _report):
            asyncio.run(broadcast_mod.process_scheduled_broadcasts(ctx_empty))
        assert reported == [(1, 0, 0)], reported
        assert db.get_scheduled_broadcast(bid_empty) is None
        assert any(
            b.id == bid_empty
            for b in db.get_sent_broadcasts(retention_days=3650)
        )

        assert not db.update_subscription(999, 1, message_template="x")

    import premium as prem

    with tempfile.TemporaryDirectory() as gate_tmp:
        gate_db = SqliteDatabase(Path(gate_tmp) / "gate.db")
        free_sync_owner = 88006
        gate_db.upsert_user(free_sync_owner)
        prem.ensure_trial_expired(gate_db, free_sync_owner)
        plimit = prem.free_active_limit()
        for i in range(plimit):
            gate_db.add_subscription(
                owner_id=free_sync_owner,
                twitch_username=f"on{i}",
                twitch_user_id=f"on{i}",
                message_template="t",
                dest_type="dm",
                chat_id=free_sync_owner,
                thread_id=None,
                enabled=True,
            )
        _, _, _, _, capped_subs, _ = import_followed_as_subscriptions(
            gate_db,
            free_sync_owner,
            [{"broadcaster_id": "9001", "broadcaster_login": "over"}],
            template="t",
            limit=25,
            enabled=True,
        )
        assert len(capped_subs) == 1 and capped_subs[0].enabled is False

        # Delivery pause frees active slots; resume respects free active cap.
        from handlers.delivery import apply_chat_unreachable, clear_chat_unreachable

        pause_owner = 88016
        pause_chat = -10088016
        gate_db.upsert_user(pause_owner)
        prem.ensure_trial_expired(gate_db, pause_owner)
        pause_ids: list[int] = []
        for i in range(plimit):
            pause_ids.append(
                gate_db.add_subscription(
                    owner_id=pause_owner,
                    twitch_username=f"dp{i}",
                    twitch_user_id=f"dp{i}",
                    message_template="t",
                    dest_type="channel",
                    chat_id=pause_chat,
                    thread_id=None,
                    enabled=True,
                )
            )
        assert apply_chat_unreachable(gate_db, pause_chat) == plimit
        assert gate_db.count_enabled_subscriptions(pause_owner) == 0
        # Fill free slots while delivery-paused.
        filler = gate_db.add_subscription(
            owner_id=pause_owner,
            twitch_username="filler",
            twitch_user_id="filler",
            message_template="t",
            dest_type="dm",
            chat_id=pause_owner,
            thread_id=None,
            enabled=True,
        )
        assert gate_db.get_subscription(filler, pause_owner).enabled is True
        clear_chat_unreachable(gate_db, pause_chat)
        # One slot taken by filler → only plimit-1 of delivery-paused can re-enable.
        reenabled = sum(
            1
            for sid in pause_ids
            if gate_db.get_subscription(sid, pause_owner).enabled
        )
        assert reenabled == plimit - 1
        still_paused_flag = sum(
            1
            for sid in pause_ids
            if gate_db.get_subscription(sid, pause_owner).delivery_paused
        )
        assert still_paused_flag == 0
        assert (
            sum(
                1
                for sid in pause_ids
                if not gate_db.get_subscription(sid, pause_owner).enabled
            )
            == 1
        )

        restore_owner = 88007
        gate_db.upsert_user(restore_owner)
        restore_ids: list[int] = []
        for login in ("rc1", "rc2", "rc3"):
            sid = gate_db.add_subscription(
                owner_id=restore_owner,
                twitch_username=login,
                twitch_user_id=login,
                message_template="t",
                dest_type="dm",
                chat_id=restore_owner,
                thread_id=None,
                enabled=False,
            )
            assert gate_db.delete_subscription(sid, restore_owner, to_cart=True)
            items = gate_db.list_deleted_subscriptions(
                restore_owner, days=30, is_demo=False, limit=10
            )
            restore_ids = [int(i.cart_id) for i in items]
        type_owner = 88008
        gate_db.upsert_user(type_owner)
        live_sid = gate_db.add_subscription(
            owner_id=type_owner,
            twitch_username="live1",
            twitch_user_id="live1",
            message_template="t",
            dest_type="dm",
            chat_id=type_owner,
            thread_id=None,
            enabled=False,
        )
        cat_sid = gate_db.add_subscription(
            owner_id=type_owner,
            twitch_username="cat1",
            twitch_user_id="cat1",
            message_template="t",
            dest_type="dm",
            chat_id=type_owner,
            thread_id=None,
            enabled=False,
            notify_on_live=False,
            notify_on_category_change=True,
        )
        assert gate_db.delete_subscription(live_sid, type_owner, to_cart=True)
        assert gate_db.delete_subscription(cat_sid, type_owner, to_cart=True)
        typed = gate_db.list_deleted_subscriptions(
            type_owner, days=30, is_demo=False, limit=10
        )
        by_login = {i.twitch_username: i.alert_type for i in typed}
        assert by_login["live1"] == "live"
        assert by_login["cat1"] == "category"
        restored_n, enabled_n = gate_db.restore_deleted_subscriptions(
            restore_owner, restore_ids, days=30, is_demo=False, max_enabled=1
        )
        assert restored_n == 3 and enabled_n == 1
        assert gate_db.count_enabled_subscriptions(restore_owner) == 1

    assert parse_admin_user_ids("") == frozenset()
    assert parse_admin_user_ids("123, 456") == frozenset({123, 456})
    assert _parse_sb_edit_f_id("sb_edit_f:42:text") == 42
    assert _parse_sb_edit_f_id("sb_edit_f:7:time") == 7
    assert "⏸" in tr("sync_disable", "ru")
    assert "🔴" in tr("toggle_off", "ru")
    assert "🟢" in tr("toggle_on", "ru")

    from translate import markdown_to_telegram_html

    assert translate_text("hello", target_lang="en", source_lang="en") == "hello"
    # Plain text must not force DeepL HTML mode (avoids &#x27; in alerts).
    from unittest.mock import MagicMock, patch

    with patch("config.DEEPL_API_KEY", "test-key"), patch(
        "translate.requests.post"
    ) as post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.ok = True
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"translations": [{"text": "привет"}]}
        post.return_value = mock_resp
        assert translate_text("hello", target_lang="ru", source_lang="en") == "привет"
        sent = post.call_args.kwargs["data"]
        assert "tag_handling" not in sent
        assert (
            translate_text(
                "<b>hi</b>", target_lang="ru", source_lang="en"
            )
            == "привет"
        )
        sent_html = post.call_args.kwargs["data"]
        assert sent_html.get("tag_handling") == "html"

    # DeepL 456 → leave text untranslated (no RapidAPI fallback).
    with patch("config.DEEPL_API_KEY", "test-key"), patch(
        "translate.requests.post"
    ) as post:
        deepl_resp = MagicMock()
        deepl_resp.status_code = 456
        deepl_resp.text = "Quota exceeded"
        post.return_value = deepl_resp
        assert translate_text("hello", target_lang="ru", source_lang="en") == "hello"
        assert post.call_count == 1
    from twitch import localize_igdb_summary, _IGDB_SUMMARY_TR_CACHE

    with patch("config.DEEPL_API_KEY", "x"), patch(
        "translate.translate_text",
        return_value="Baldur&#x27;s Gate и другие",
    ):
        assert (
            localize_igdb_summary("Baldur's Gate and others", "ru")
            == "Baldur's Gate и другие"
        )
    # Durable DB cache: second call must not hit DeepL.
    with tempfile.TemporaryDirectory() as tr_tmp:
        tr_db = SqliteDatabase(Path(tr_tmp) / "igdb_tr.db")
        _IGDB_SUMMARY_TR_CACHE.clear()
        with patch("config.DEEPL_API_KEY", "x"), patch(
            "translate.translate_text",
            return_value="Кэш перевод",
        ) as translate_mock:
            assert (
                localize_igdb_summary("Cached game blurb", "ru", db=tr_db)
                == "Кэш перевод"
            )
            assert translate_mock.call_count == 1
            _IGDB_SUMMARY_TR_CACHE.clear()
            assert (
                localize_igdb_summary("Cached game blurb", "ru", db=tr_db)
                == "Кэш перевод"
            )
            assert translate_mock.call_count == 1
    assert (
        markdown_to_telegram_html("**Доказательства**\n\n- item")
        == "<b>Доказательства</b>\n\n- item"
    )
    assert (
        markdown_to_telegram_html("[logs](https://example.com)")
        == '<a href="https://example.com">logs</a>'
    )
    assert build_translations("hello", "en", {"en"}) == {"en": "hello"}
    assert build_translations("hello", "en", {"en", "ru"})["en"] == "hello"

    import premium as prem
    from premium import (
        apply_features_payment,
        apply_lifetime_payment,
        apply_stars_payment,
        invoice_payload,
        parse_invoice_payload,
        start_trial,
    )
    from i18n import premium_features_keyboard

    parsed = parse_invoice_payload(invoice_payload(7, "month"))
    assert parsed is not None and parsed.user_id == 7 and parsed.kind == "month"
    assert parse_invoice_payload("premium:7").kind == "legacy"
    assert parse_invoice_payload("other") is None
    feat_p = parse_invoice_payload(
        invoice_payload(3, "feat", ["advanced_mode", "alert_history"])
    )
    assert feat_p is not None and feat_p.features == ("advanced_mode", "alert_history")
    # Legacy feature ids are stripped from new invoices → invalid empty feat payload.
    assert parse_invoice_payload(invoice_payload(3, "feat", ["delay", "repeat"])) is None
    ch_p = parse_invoice_payload(
        invoice_payload(
            9, "channel", twitch_user_id="42", twitch_login="StreamerX"
        )
    )
    assert ch_p is not None and ch_p.kind == "channel"
    assert ch_p.user_id == 9 and ch_p.twitch_user_id == "42"
    assert ch_p.twitch_login == "streamerx"
    gift_p = parse_invoice_payload(invoice_payload(11, "gift_month"))
    assert gift_p is not None and gift_p.kind == "gift_month" and gift_p.user_id == 11
    assert parse_invoice_payload(invoice_payload(11, "gift_year")).kind == "gift_year"
    assert parse_invoice_payload(invoice_payload(11, "gift_life")).kind == "gift_life"
    attributed = prem.attach_invoice_attribution(
        invoice_payload(7, "feat", ["alert_types"]), "premium_gate", "alert_types"
    )
    attr_parsed = parse_invoice_payload(attributed)
    assert attr_parsed is not None
    assert attr_parsed.kind == "feat" and attr_parsed.features == ("alert_types",)
    assert attr_parsed.source == "premium_gate"
    assert attr_parsed.source_feature == "alert_types"
    assert parse_invoice_payload(invoice_payload(7, "month")).source == ""
    assert prem.attach_invoice_attribution(invoice_payload(1, "month"), "") == invoice_payload(
        1, "month"
    )
    assert prem.gift_plan_kind("gift_month") == "month"
    from config import FREE_CHAT_ID, PREMIUM_CHANNEL_STARS

    assert FREE_CHAT_ID == -1002155969539
    assert PREMIUM_CHANNEL_STARS >= 1
    _cfg_src = Path(__file__).resolve().parents[1].joinpath("config.py").read_text(
        encoding="utf-8"
    )
    assert 'PREMIUM_CHANNEL_STARS", "300")' in _cfg_src
    # Channel advertising: monthly Stars sub — active only while until_unix > now.
    with tempfile.TemporaryDirectory() as _ch_dir:
        ch_db = SqliteDatabase(Path(_ch_dir) / "channel_ad.db")
        now = int(time.time())
        ch_db.upsert_premium_channel(
            twitch_user_id="ch1",
            twitch_login="adstreamer",
            display_name="Ad Streamer",
            owner_telegram_id=42,
            charge_id="chg_ch1",
            until_unix=now + 3600,
        )
        assert ch_db.is_premium_channel_login("adstreamer")
        assert prem.is_promo_channel("adstreamer", ch_db)
        assert [c.twitch_login for c in ch_db.list_premium_channels_for_owner(42)] == [
            "adstreamer"
        ]
        ch_parsed = parse_invoice_payload(
            invoice_payload(
                42, "channel", twitch_user_id="ch1", twitch_login="adstreamer"
            )
        )
        assert ch_parsed is not None
        assert prem.is_purchase_renewal(ch_db, ch_parsed) is True
        prem.apply_premium_channel_payment(
            ch_db,
            42,
            twitch_user_id="ch1",
            twitch_login="adstreamer",
            display_name="Ad Streamer",
            charge_id="chg_ch1_renew",
            until_unix=now + 7200,
            stars_paid=300,
        )
        renewed = ch_db.get_premium_channel("ch1")
        assert renewed is not None and renewed.until_unix == now + 7200
        assert renewed.charge_id == "chg_ch1_renew"
        ch_db.upsert_premium_channel(
            twitch_user_id="ch1",
            twitch_login="adstreamer",
            display_name="Ad Streamer",
            owner_telegram_id=42,
            charge_id="chg_ch1_renew",
            until_unix=now - 10,
        )
        assert not ch_db.is_premium_channel_login("adstreamer")
        assert not prem.is_promo_channel("adstreamer", ch_db)
        assert ch_db.list_premium_channels() == []
    from telegram.constants import ChatMemberStatus

    assert hasattr(ChatMemberStatus, "OWNER")
    assert not hasattr(ChatMemberStatus, "CREATOR")
    assert hasattr(ChatMemberStatus, "BANNED")
    assert not hasattr(ChatMemberStatus, "KICKED")
    # Bot API 7.0 removed Message.forward_from_chat; a personal forward must
    # return no chat instead of raising AttributeError in the wizard.
    import asyncio

    from telegram import (
        Chat,
        MessageOriginChannel,
        MessageOriginChat,
        MessageOriginHiddenUser,
        MessageOriginUser,
        User,
    )

    from bot import (
        _delivery_fail_chat_label,
        _delivery_fail_notice_due,
        _extract_forward_chat,
        _membership_check_blocked,
        _parse_dest_input,
        _user_can_manage_chat,
    )

    _now = datetime.now(timezone.utc)
    _pm = Chat(id=7, type="private")
    _fwd_user = Message(
        message_id=1,
        date=_now,
        chat=_pm,
        forward_origin=MessageOriginUser(
            date=_now, sender_user=User(id=5, first_name="A", is_bot=False)
        ),
    )
    try:
        _ = _fwd_user.forward_from_chat
        raise AssertionError("Message.forward_from_chat must be removed")
    except AttributeError:
        pass
    assert _extract_forward_chat(_fwd_user) == (None, None)
    _fwd_hidden = Message(
        message_id=2,
        date=_now,
        chat=_pm,
        forward_origin=MessageOriginHiddenUser(date=_now, sender_user_name="anon"),
    )
    assert _extract_forward_chat(_fwd_hidden) == (None, None)
    _fwd_channel = Message(
        message_id=3,
        date=_now,
        chat=_pm,
        forward_origin=MessageOriginChannel(
            date=_now, chat=Chat(id=-100123, type="channel"), message_id=9
        ),
    )
    assert _extract_forward_chat(_fwd_channel) == (-100123, None)
    _fwd_group = Message(
        message_id=4,
        date=_now,
        chat=_pm,
        message_thread_id=30,
        forward_origin=MessageOriginChat(
            date=_now, sender_chat=Chat(id=-100999, type="supergroup")
        ),
    )
    assert _extract_forward_chat(_fwd_group) == (-100999, 30)
    # Same path as the wizard DEST_CHAT step: DM forward → hint, no crash.
    _cid, _tid, _err = asyncio.run(_parse_dest_input(None, _fwd_user, "group", "ru"))
    assert _cid is None and _tid is None and _err == tr("fwd_from_dm", "ru")
    _cid, _tid, _err = asyncio.run(_parse_dest_input(None, _fwd_channel, "channel", "ru"))
    assert (_cid, _tid, _err) == (-100123, None, None)
    assert _membership_check_blocked(BadRequest("Member list is inaccessible"))
    assert not _membership_check_blocked(BadRequest("User not found"))

    class _BotMemberOk:
        async def get_chat_member(self, chat_id, user_id):
            from telegram.constants import ChatMemberStatus

            class _Member:
                status = ChatMemberStatus.ADMINISTRATOR

            return _Member()

    class _BotMemberBlocked:
        async def get_chat_member(self, chat_id, user_id):
            raise BadRequest("Member list is inaccessible")

    assert asyncio.run(_user_can_manage_chat(_BotMemberOk(), -1001, 42)) is True
    assert asyncio.run(_user_can_manage_chat(_BotMemberBlocked(), -1001, 42)) is None
    _now = datetime(2026, 8, 23, 12, 0, tzinfo=timezone.utc)
    assert _delivery_fail_notice_due(99, now=_now)
    from bot import _delivery_fail_notified

    _delivery_fail_notified[99] = _now - timedelta(hours=1)
    assert not _delivery_fail_notice_due(99, now=_now)
    _delivery_fail_notified[99] = _now - timedelta(hours=25)
    assert _delivery_fail_notice_due(99, now=_now)
    _delivery_fail_notified.pop(99, None)
    from handlers.delivery import (
        _media_fallback_notice_due,
        _media_fallback_notified,
    )

    assert _media_fallback_notice_due(88, now=_now)
    _media_fallback_notified[88] = _now
    assert not _media_fallback_notice_due(88, now=_now)
    _media_fallback_notified.pop(88, None)
    assert "media_fallback_notice" in Path("locales/ru.json").read_text(encoding="utf-8")
    assert "media_fallback_notice" in Path("locales/en.json").read_text(encoding="utf-8")
    assert _delivery_fail_chat_label("My Group", -1001980871389) == (
        "My Group (-1001980871389)"
    )
    assert _delivery_fail_chat_label("-1001980871389", -1001980871389) == (
        "-1001980871389"
    )
    from i18n import delivery_fail_notice_keyboard

    kb = delivery_fail_notice_keyboard(42, "ru")
    assert kb.inline_keyboard[0][0].callback_data == "edit:42"
    assert kb.inline_keyboard[1][0].callback_data == "delivery_fail_del:42"
    # PTB 21.8+: subscription_expiration_date is datetime (same formula as premium_handlers)
    stars_exp = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)
    until_sub = int(stars_exp.timestamp()) if stars_exp is not None else 0
    assert until_sub == int(stars_exp.timestamp())
    none_exp = None
    assert (int(none_exp.timestamp()) if none_exp is not None else 0) == 0
    try:
        int(stars_exp)
        raise AssertionError("int(datetime) must raise TypeError")
    except TypeError:
        pass
    assert prem.stars_price(249097744) == 1
    assert prem.stars_year_price(249097744) == 1
    assert prem.stars_lifetime_price(249097744) == 1
    assert prem.stars_feature_price(249097744) == 1
    assert prem.has_custom_stars_price(249097744)
    assert not prem.has_custom_stars_price(1)
    assert prem.stars_price() == prem.stars_price(1)
    assert prem.stars_feature_price() == prem.stars_feature_price(1)
    assert "5" in _premium_gate_text("ru", "active_limit", "отмените")
    assert "Типы кроме старта стрима" in _premium_gate_text(
        "ru", "alert_type", "отмените"
    )
    assert "функция Premium" in _premium_gate_text(
        "ru", "delay", "пропустите шаг"
    )

    # Share token snapshot + list pagination chunks + free edit resets advanced fields.
    from db.models import _subscription_cart_snapshot
    from handlers.subscriptions import (
        _PICK_PAGE_SIZE,
        _build_subs_list_pages,
        _edit_pick_keyboard,
        _format_sub_line,
        _subs_toggle_keyboard,
    )

    with tempfile.TemporaryDirectory() as share_tmp:
        share_db = SqliteDatabase(Path(share_tmp) / "share.db")
        share_db.upsert_user(9001)
        share_db.set_user_locale(9001, "ru")
        src_id = share_db.add_subscription(
            owner_id=9001,
            twitch_username="sharechan",
            twitch_user_id="uid_share",
            message_template="hi {username}",
            dest_type="channel",
            chat_id=-100111,
            thread_id=7,
            delay_minutes=15,
            suppress_repeat_minutes=30,
            ignore_keywords="spoiler",
            use_global_ignore=True,
            attach_chat_button=True,
            delete_previous=True,
            notify_delete_fail=True,
            enabled=True,
        )
        src = share_db.get_subscription(src_id, 9001)
        assert src is not None
        snap = _subscription_cart_snapshot(src)
        token = share_db.ensure_alert_share_token(9001, src_id, snap)
        assert token
        assert share_db.ensure_alert_share_token(9001, src_id, snap) == token
        loaded = share_db.get_alert_share_snapshot(token)
        assert loaded is not None
        assert loaded["twitch_username"] == "sharechan"
        assert loaded["delay_minutes"] == 15
        assert loaded["ignore_keywords"] == "spoiler"

        share_db.upsert_user(9002)
        share_db.set_user_locale(9002, "ru")
        assert prem.may_enable_subscription(share_db, 9002)
        cloned_id = share_db.add_subscription(
            owner_id=9002,
            twitch_username=str(loaded["twitch_username"]),
            twitch_user_id=str(loaded["twitch_user_id"]),
            message_template=str(loaded["message_template"]),
            dest_type="dm",
            chat_id=9002,
            thread_id=None,
            delete_previous=bool(loaded.get("delete_previous")),
            notify_delete_fail=bool(loaded.get("notify_delete_fail")),
            disable_link_preview=bool(loaded.get("disable_link_preview")),
            strip_name_mentions=bool(loaded.get("strip_name_mentions")),
            attach_chat_button=bool(loaded.get("attach_chat_button")),
            delay_minutes=int(loaded.get("delay_minutes") or 0),
            suppress_repeat_minutes=int(loaded.get("suppress_repeat_minutes") or 0),
            ignore_keywords=str(loaded.get("ignore_keywords") or ""),
            use_global_ignore=bool(loaded.get("use_global_ignore")),
            enabled=True,
            from_twitch_sync=False,
            from_watch_suggest=False,
            is_demo=False,
        )
        cloned = share_db.get_subscription(cloned_id, 9002)
        assert cloned is not None
        assert cloned.dest_type == "dm"
        assert cloned.chat_id == 9002
        assert cloned.thread_id is None
        assert cloned.delay_minutes == 15
        assert cloned.ignore_keywords == "spoiler"
        assert cloned.attach_chat_button is True

        # Free user without advanced_mode: opening edit resets premium fields.
        assert not prem.has_feature_sync(share_db, 9002, "advanced_mode")
        share_db.update_subscription(
            cloned_id,
            9002,
            ignore_keywords="",
            use_global_ignore=False,
            delay_minutes=0,
            suppress_repeat_minutes=0,
            attach_chat_button=False,
            delete_previous=False,
            notify_delete_fail=False,
            delete_other_alerts=False,
        )
        reset = share_db.get_subscription(cloned_id, 9002)
        assert reset is not None
        assert reset.delay_minutes == 0
        assert reset.ignore_keywords == ""
        assert reset.attach_chat_button is False

        line = _format_sub_line(src, "ru", 1)
        assert "Поделиться оповещением" not in line
        assert "• Оповещение: начало стрима" in line
        assert "• Кнопка чата: да" in line
        assert "Отложенная отправка" in line or "15" in line
        assert "Обложка: нет" not in line
        assert "Изображение: нет" not in line
        assert "Игнорировать ключевые слова: нет" not in line
        assert "<a href" not in line
        # Cart list reuses the same card via snapshot → Subscription rebuild.
        from db.models import subscription_from_cart_snapshot

        cart_sub = subscription_from_cart_snapshot(snap, sub_id=1, owner_id=9001)
        cart_line = _format_sub_line(cart_sub, "ru", 1)
        assert "• Оповещение: начало стрима" in cart_line
        assert "• Кнопка чата: да" in cart_line
        assert cart_sub.delay_minutes == 15
        assert cart_sub.twitch_username == "sharechan"
        kb_rows = _subs_toggle_keyboard(share_db, 9001, "ru", [src])
        assert len(kb_rows) >= 2
        assert [b.callback_data for b in kb_rows[0]] == [
            f"toggle:{src.id}",
            f"edit:{src.id}",
        ]
        delete_cbs = [b.callback_data for b in kb_rows[1]]
        assert f"list_del:{src.id}" in delete_cbs
        share_cbs = [
            b.callback_data
            for row in kb_rows
            for b in row
            if (b.callback_data or "").startswith("share_show:")
        ]
        assert share_cbs == [f"share_show:{src.id}"]
        assert all(
            (src.twitch_username or "") in (b.text or "")
            for row in kb_rows
            for b in row
            if b.callback_data
        )

        long_blocks = [
            (f"block-{i}\n" + ("x" * 500), src) for i in range(12)
        ]
        pages = _build_subs_list_pages("title\n", long_blocks)
        assert len(pages) > 1
        short_blocks = [(f"short-{i}", src) for i in range(_PICK_PAGE_SIZE + 3)]
        short_pages = _build_subs_list_pages("title\n", short_blocks)
        assert len(short_pages) > 1
        assert len(short_pages[0][1]) == _PICK_PAGE_SIZE
        assert len(short_pages[1][1]) == 3
        many = [
            share_db.get_subscription(
                share_db.add_subscription(
                    owner_id=9001,
                    twitch_username=f"u{i}",
                    twitch_user_id=f"id{i}",
                    message_template="t",
                    dest_type="dm",
                    chat_id=9001,
                    thread_id=None,
                    enabled=False,
                ),
                9001,
            )
            for i in range(_PICK_PAGE_SIZE + 3)
        ]
        many = [s for s in many if s is not None]
        kb0 = _edit_pick_keyboard(share_db, 9001, many, page=0)
        kb1 = _edit_pick_keyboard(share_db, 9001, many, page=1)
        assert any(
            (b.callback_data or "").startswith("edit_page:")
            for row in kb0.inline_keyboard
            for b in row
        )
        assert any(
            (b.callback_data or "") == "edit_page:0"
            for row in kb1.inline_keyboard
            for b in row
        )

    # Admin refund removed: no refundStarPayment in app code.
    # Telegram refunded_payment update must still revoke entitlements.
    with tempfile.TemporaryDirectory() as refund_tmp:
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from premium import (
            apply_features_payment,
            get_status,
            prorate_refund_surcharge_stars,
            record_refund_surcharge_for_charge,
            refund_surcharge_for_features,
            revoke_premium_for_charge,
        )
        from premium_handlers import refunded_premium_payment

        assert (
            prorate_refund_surcharge_stars(
                stars=20, paid_unix=1000, refund_unix=1000 + 7 * 86400, until_unix=1000 + 30 * 86400
            )
            == 5
        )

        from premium import (
            PremiumStatus,
            feature_billing_anchor_until,
            feature_checkout_stars,
            prorate_remaining_stars,
            stars_feature_price,
            stars_period,
        )

        period = stars_period()
        now = 1_700_000_000
        # Half period left → half price (ceil).
        assert (
            prorate_remaining_stars(
                stars=20, now=now, until_unix=now + period // 2, period=period
            )
            == 10
        )
        assert (
            prorate_remaining_stars(
                stars=20, now=now, until_unix=now + period, period=period
            )
            == 20
        )
        assert (
            prorate_remaining_stars(
                stars=20, now=now, until_unix=now - 1, period=period
            )
            == 0
        )
        st_anchor = PremiumStatus(
            permanent=False,
            stars_until=0,
            stars_charge_id="",
            stars_canceled=False,
            twitch_active=False,
            twitch_user_id="",
            features={"alert_types": now + 10 * 86400, "ai_clips": now + 20 * 86400},
        )
        assert feature_billing_anchor_until(st_anchor, now=now) == now + 10 * 86400
        # Prefer auto-renewing feature over an earlier canceled one-shot.
        st_pref = PremiumStatus(
            permanent=False,
            stars_until=0,
            stars_charge_id="",
            stars_canceled=False,
            twitch_active=False,
            twitch_user_id="",
            features={
                "alert_types": now + 5 * 86400,
                "ai_clips": now + 20 * 86400,
            },
            feature_canceled={"alert_types": True},
        )
        assert feature_billing_anchor_until(st_pref, now=now) == now + 20 * 86400
        assert feature_billing_anchor_until(
            PremiumStatus(
                permanent=False,
                stars_until=0,
                stars_charge_id="",
                stars_canceled=False,
                twitch_active=False,
                twitch_user_id="",
            ),
            now=now,
        ) == 0
        unit = stars_feature_price()
        charge, sub_period, prorate_until = feature_checkout_stars(
            None, 2, anchor_until=now + 10 * 86400, now=now
        )
        assert sub_period is None and prorate_until == now + 10 * 86400
        assert charge == 2 * prorate_remaining_stars(
            stars=unit, now=now, until_unix=now + 10 * 86400, period=period
        )
        # Exactly one period left → full price with auto-renew (aligned renew).
        full_aligned, sub_aligned, no_prorate_aligned = feature_checkout_stars(
            None, 1, anchor_until=now + period, now=now
        )
        assert (
            full_aligned == unit
            and sub_aligned == period
            and no_prorate_aligned == 0
        )
        full, sub_full, no_prorate = feature_checkout_stars(
            None, 2, anchor_until=0, now=now
        )
        assert full == 2 * unit and sub_full == period and no_prorate == 0

        rdb = SqliteDatabase(Path(refund_tmp) / "refund.db")
        uid = 424242
        rdb.upsert_user(uid)
        feat_charge = "stx" + ("A" * 40)
        until = int(datetime.now(timezone.utc).timestamp()) + 86400 * 30
        apply_features_payment(
            rdb,
            uid,
            feature_ids=["advanced_mode", "twitch_sync"],
            charge_id=feat_charge,
            until_unix=until,
            stars_paid=100,
        )
        rdb.set_advanced_mode_setting(uid, True)
        assert rdb.find_user_id_by_premium_charge(feat_charge) == uid
        revoked = revoke_premium_for_charge(rdb, uid, feat_charge)
        assert "advanced_mode" in revoked and "twitch_sync" in revoked
        st = get_status(rdb, uid)
        assert not st.feature_active("advanced_mode")
        assert not st.feature_active("twitch_sync")
        assert rdb.get_advanced_mode_setting(uid) is False
        assert rdb.find_user_id_by_premium_charge(feat_charge) is None

        feat_charge2 = "stx" + ("C" * 40)
        paid = int(datetime.now(timezone.utc).timestamp()) - 7 * 86400
        until2 = paid + 30 * 86400
        apply_features_payment(
            rdb,
            uid,
            feature_ids=["alert_types"],
            charge_id=feat_charge2,
            until_unix=until2,
            stars_paid=20,
        )
        rdb.record_premium_purchase(
            user_id=uid,
            charge_id=feat_charge2,
            kind="feat",
            stars=20,
            features="alert_types",
            until_unix=until2,
        )
        with rdb._conn() as conn:
            conn.execute(
                "UPDATE premium_purchases SET paid_at = datetime(?, 'unixepoch') WHERE charge_id = ?",
                (paid, feat_charge2),
            )
        added = record_refund_surcharge_for_charge(
            rdb, uid, feat_charge2, refund_unix=paid + 7 * 86400
        )
        assert added == 5
        assert refund_surcharge_for_features(rdb, uid, ["alert_types"]) == 5

        app = MagicMock()
        app.bot_data = {"db": rdb}
        bot2 = MagicMock()
        bot2.edit_user_star_subscription = AsyncMock(return_value=True)
        ctx = MagicMock()
        ctx.application = app
        ctx.bot = bot2
        # Second charge for refunded_payment path (fresh purchase + surcharge).
        feat_charge3 = "stx" + ("D" * 40)
        paid3 = int(datetime.now(timezone.utc).timestamp()) - 10 * 86400
        until3 = paid3 + 30 * 86400
        apply_features_payment(
            rdb,
            uid,
            feature_ids=["extra_alerts"],
            charge_id=feat_charge3,
            until_unix=until3,
            stars_paid=20,
        )
        rdb.record_premium_purchase(
            user_id=uid,
            charge_id=feat_charge3,
            kind="feat",
            stars=20,
            features="extra_alerts",
            until_unix=until3,
        )
        with rdb._conn() as conn:
            conn.execute(
                "UPDATE premium_purchases SET paid_at = datetime(?, 'unixepoch') WHERE charge_id = ?",
                (paid3, feat_charge3),
            )
        rp = MagicMock()
        rp.telegram_payment_charge_id = feat_charge3
        rp.total_amount = 20
        msg = MagicMock()
        msg.refunded_payment = rp
        upd = MagicMock()
        upd.message = msg
        upd.effective_user = MagicMock(id=uid)
        asyncio.run(refunded_premium_payment(upd, ctx))
        assert not get_status(rdb, uid).feature_active("extra_alerts")
        assert refund_surcharge_for_features(rdb, uid, ["extra_alerts"]) >= 1
        bot2.edit_user_star_subscription.assert_awaited()

        # User-initiated refund: mark user_refund → no leftover-days surcharge.
        from premium import (
            list_user_refundable_purchases,
            purchase_within_user_refund_window,
            user_has_refundable_premium,
        )

        feat_charge4 = "stx" + ("E" * 40)
        paid4 = int(datetime.now(timezone.utc).timestamp()) - 1 * 86400
        until4 = paid4 + 30 * 86400
        apply_features_payment(
            rdb,
            uid,
            feature_ids=["ai_clips"],
            charge_id=feat_charge4,
            until_unix=until4,
            stars_paid=20,
        )
        rdb.record_premium_purchase(
            user_id=uid,
            charge_id=feat_charge4,
            kind="feat",
            stars=20,
            features="ai_clips",
            until_unix=until4,
        )
        with rdb._conn() as conn:
            conn.execute(
                "UPDATE premium_purchases SET paid_at = datetime(?, 'unixepoch') WHERE charge_id = ?",
                (paid4, feat_charge4),
            )
        assert user_has_refundable_premium(rdb, uid)
        rows4 = list_user_refundable_purchases(rdb, uid)
        assert any(r.charge_id == feat_charge4 for r in rows4)
        purchase4 = rdb.get_premium_purchase_by_charge(feat_charge4)
        assert purchase_within_user_refund_window(purchase4)
        rdb.set_premium_purchase_user_refund(feat_charge4, user_refund=True)
        assert record_refund_surcharge_for_charge(
            rdb, uid, feat_charge4, refund_unix=paid4 + 1 * 86400
        ) == 0
        assert refund_surcharge_for_features(rdb, uid, ["ai_clips"]) == 0
        assert not any(
            r.charge_id == feat_charge4
            for r in list_user_refundable_purchases(rdb, uid)
        )

    with tempfile.TemporaryDirectory() as purge_tmp:
        pdb = SqliteDatabase(Path(purge_tmp) / "purge_blocked.db")
        gone = 77001
        stay = 77002
        fresh = 77003
        pdb.upsert_user(gone)
        pdb.upsert_user(stay)
        pdb.upsert_user(fresh)
        pdb.add_subscription(
            gone, "x", "x", "t", "dm", gone, None, enabled=True
        )
        pdb.set_bot_blocked(gone, True)
        pdb.set_bot_blocked(stay, True)
        pdb.set_bot_blocked(fresh, True)
        now = int(datetime.now(timezone.utc).timestamp())
        pdb.set_bot_blocked_at(gone, now - 400 * 86400)
        pdb.set_bot_blocked_at(stay, now - 10 * 86400)
        first_fresh = pdb.get_bot_blocked_at(fresh)
        pdb.set_bot_blocked(fresh, False)
        assert pdb.get_bot_blocked_at(fresh) is None
        pdb.set_bot_blocked(fresh, True)
        again = pdb.get_bot_blocked_at(fresh)
        assert again is not None and again >= first_fresh
        removed = pdb.purge_expired_blocked_users(now_unix=now, retention_days=365)
        assert removed == 1
        assert pdb.user_exists(gone) is False
        assert pdb.get_subscriptions_by_owner(gone) == []
        assert pdb.user_exists(stay) is True
        assert pdb.is_bot_blocked(stay) is True
        assert pdb.user_exists(fresh) is True

    with tempfile.TemporaryDirectory() as inactive_tmp:
        idb = SqliteDatabase(Path(inactive_tmp) / "purge_inactive.db")
        ghost = 88001
        active = 88002
        paid = 88003
        # Setters / block must not create users without /start (upsert_user).
        idb.set_bot_blocked(ghost, True)
        idb.set_user_locale(ghost, "ru")
        assert idb.user_exists(ghost) is False
        idb.upsert_user(ghost)
        idb.upsert_user(active)
        idb.upsert_user(paid)
        idb.set_premium_permanent(paid, True)
        now = int(datetime.now(timezone.utc).timestamp())
        with idb._conn() as conn:
            conn.execute(
                "UPDATE users SET last_interaction_at = ? WHERE user_id = ?",
                (now - 400 * 86400, ghost),
            )
            conn.execute(
                "UPDATE users SET last_interaction_at = ? WHERE user_id = ?",
                (now - 10 * 86400, active),
            )
            conn.execute(
                "UPDATE users SET last_interaction_at = ? WHERE user_id = ?",
                (now - 400 * 86400, paid),
            )
        idb.touch_user_interaction(active, at_unix=now)
        with idb._conn() as conn:
            row = conn.execute(
                "SELECT last_interaction_at FROM users WHERE user_id = ?",
                (active,),
            ).fetchone()
        assert int(row["last_interaction_at"]) >= now - 5
        removed = idb.purge_inactive_users(
            now_unix=now, retention_days=365, keep_user_ids=frozenset()
        )
        assert removed == 1
        assert idb.user_exists(ghost) is False
        assert idb.user_exists(active) is True
        assert idb.user_exists(paid) is True

    with tempfile.TemporaryDirectory() as log_tmp:
        ldb = SqliteDatabase(Path(log_tmp) / "purge_logs.db")
        ldb.upsert_user(99001)
        old = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
        fresh = datetime.now(timezone.utc).isoformat()
        with ldb._conn() as conn:
            conn.execute(
                """
                INSERT INTO follow_monitor_events (
                    owner_id, event_type, twitch_user_id, login,
                    display_name, detected_at
                ) VALUES (?, 'follow', '1', 'a', 'A', ?),
                         (?, 'follow', '2', 'b', 'B', ?)
                """,
                (99001, old, 99001, fresh),
            )
            conn.execute(
                "INSERT INTO chat_send_daily (owner_id, day, count) VALUES (?, ?, 1), (?, ?, 2)",
                (
                    99001,
                    (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat(),
                    99001,
                    datetime.now(timezone.utc).date().isoformat(),
                ),
            )
        purged = ldb.purge_stale_log_tables()
        assert purged.get("follow_monitor_events", 0) == 1
        assert purged.get("chat_send_daily", 0) == 1
        assert ldb.count_follow_monitor_events(99001) == 1
        assert ldb.get_chat_send_count(
            99001, datetime.now(timezone.utc).date().isoformat()
        ) == 2

        # Ops-only group/channel delivery log: write + 30-day purge; never in alert_history.
        from config import ALERT_DELIVERY_LOG_DAYS

        assert ALERT_DELIVERY_LOG_DAYS == 30
        ldb.add_alert_delivery_log(
            99001,
            subscription_id=None,
            dest_type="channel",
            chat_id=-1001,
            message_id=42,
            thread_id=None,
            twitch_username="opschan",
            alert_type="live",
            stream_id="s1",
        )
        rows = ldb.list_alert_delivery_log(owner_id=99001)
        assert len(rows) == 1
        assert rows[0].dest_type == "channel"
        assert rows[0].chat_id == -1001
        assert rows[0].message_id == 42
        assert ldb.list_alert_history(99001) == []
        old_del = (
            datetime.now(timezone.utc) - timedelta(days=ALERT_DELIVERY_LOG_DAYS + 1)
        ).isoformat()
        with ldb._conn() as conn:
            conn.execute(
                "UPDATE alert_delivery_log SET sent_at = ? WHERE owner_id = ?",
                (old_del, 99001),
            )
        purged2 = ldb.purge_stale_log_tables()
        assert purged2.get("alert_delivery_log", 0) >= 1
        assert ldb.list_alert_delivery_log(owner_id=99001) == []

        # AI subscription wizard free-text log: write + 30-day purge.
        from config import AI_SUBSCRIPTION_LOG_DAYS

        assert AI_SUBSCRIPTION_LOG_DAYS == 30
        ldb.add_ai_subscription_log(
            99001,
            prompt_text="xqcow",
            outcome="confirm_shown",
            alert_type="live",
            twitch_login="xqcow",
            dest="dm",
            source="bare",
        )
        ldb.add_ai_subscription_log(
            99001,
            prompt_text="расскажи анекдот",
            outcome="rejected",
            reject_reason="not_subscription",
            source="groq",
        )
        with ldb._conn() as conn:
            fresh = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_subscription_log WHERE user_id = ?",
                (99001,),
            ).fetchone()["c"]
            assert int(fresh) == 2
            old_ai = (
                datetime.now(timezone.utc)
                - timedelta(days=AI_SUBSCRIPTION_LOG_DAYS + 1)
            ).isoformat()
            conn.execute(
                "UPDATE ai_subscription_log SET created_at = ? WHERE user_id = ?",
                (old_ai, 99001),
            )
        purged3 = ldb.purge_stale_log_tables()
        assert purged3.get("ai_subscription_log", 0) >= 2
        with ldb._conn() as conn:
            left = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_subscription_log WHERE user_id = ?",
                (99001,),
            ).fetchone()["c"]
            assert int(left) == 0
        ldb.add_ai_subscription_log(
            99001,
            prompt_text="keep-until-wipe",
            outcome="rejected",
            reject_reason="unclear",
            source="groq",
        )
        assert ldb.delete_user_data(99001) is True
        with ldb._conn() as conn:
            wiped = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_subscription_log WHERE user_id = ?",
                (99001,),
            ).fetchone()["c"]
            assert int(wiped) == 0

    with tempfile.TemporaryDirectory() as msg_tmp:
        mdb = SqliteDatabase(Path(msg_tmp) / "purge_prev.db")
        mdb.upsert_user(88001)
        sid = mdb.add_subscription(
            88001,
            "streamer",
            "tid",
            "hi",
            "group",
            -1001,
            None,
            enabled=True,
            delete_previous=True,
        )
        assert mdb.get_subs_due_previous_message_purge(
            datetime.now(timezone.utc)
        ) == []
        mdb.set_last_message_id(sid, 42)
        # Fresh timestamp — not due yet when cutoff is "now - 47h" equivalent
        fresh_due = mdb.get_subs_due_previous_message_purge(
            datetime.now(timezone.utc) - timedelta(hours=47)
        )
        assert fresh_due == []
        # Force due by treating "now" as the age cutoff
        due = mdb.get_subs_due_previous_message_purge(datetime.now(timezone.utc))
        assert len(due) == 1 and due[0].id == sid and due[0].last_message_id == 42
        mdb.set_last_message_id(sid, None)
        assert mdb.get_subs_due_previous_message_purge(
            datetime.now(timezone.utc)
        ) == []

    # Premium purchase attribution (gate/menu → pay props).
    from types import SimpleNamespace

    from premium_handlers import (
        peek_premium_attribution,
        remember_premium_attribution,
        take_premium_attribution,
    )

    app = SimpleNamespace(bot_data={})
    ctx = SimpleNamespace(application=app)
    remember_premium_attribution(
        ctx, 42, source="premium_gate", feature="twitch_sync"
    )
    assert peek_premium_attribution(ctx, 42) == {
        "source": "premium_gate",
        "feature": "twitch_sync",
    }
    remember_premium_attribution(ctx, 42, source="menu")
    assert peek_premium_attribution(ctx, 42) == {"source": "menu"}
    assert take_premium_attribution(ctx, 42) == {"source": "menu"}
    assert peek_premium_attribution(ctx, 42) == {}
    assert take_premium_attribution(ctx, 42) == {}

    with tempfile.TemporaryDirectory() as attr_tmp:
        attr_db = SqliteDatabase(Path(attr_tmp) / "attr.db")
        attr_db.upsert_user(77)
        attr_app = SimpleNamespace(bot_data={"db": attr_db})
        attr_ctx = SimpleNamespace(application=attr_app)
        remember_premium_attribution(
            attr_ctx, 77, source="premium_gate", feature="alert_types"
        )
        assert attr_db.get_premium_pay_attribution(77) == {
            "source": "premium_gate",
            "feature": "alert_types",
        }
        # Simulate bot restart: in-memory store gone, DB still has the row.
        attr_app.bot_data = {"db": attr_db}
        assert peek_premium_attribution(attr_ctx, 77) == {
            "source": "premium_gate",
            "feature": "alert_types",
        }
        assert take_premium_attribution(attr_ctx, 77) == {
            "source": "premium_gate",
            "feature": "alert_types",
        }
        assert peek_premium_attribution(attr_ctx, 77) == {}
        assert attr_db.get_premium_pay_attribution(77) is None

    from premium_handlers import _attribution_for_payment

    invoice_only = parse_invoice_payload(
        prem.attach_invoice_attribution(
            invoice_payload(55, "feat", ["alert_types"]), "menu"
        )
    )
    assert invoice_only is not None
    assert _attribution_for_payment(ctx, 55, invoice_only) == {"source": "menu"}
    remember_premium_attribution(ctx, 55, source="premium_gate", feature="alert_types")
    assert _attribution_for_payment(ctx, 55, invoice_only) == {
        "source": "premium_gate",
        "feature": "alert_types",
    }
    assert peek_premium_attribution(ctx, 55) == {}

    with tempfile.TemporaryDirectory() as pay_tmp:
        pdb = SqliteDatabase(Path(pay_tmp) / "purchases.db")
        assert pdb.record_premium_purchase(
            user_id=99,
            charge_id="stx_digest_1",
            kind="month",
            stars=100,
            until_unix=10**12,
            source="premium_gate",
            source_feature="twitch_sync",
            is_renewal=True,
        )
        assert not pdb.record_premium_purchase(
            user_id=99,
            charge_id="stx_digest_1",
            kind="month",
            stars=100,
        )
        rows = pdb.list_undigested_premium_purchases()
        assert len(rows) == 1
        assert rows[0].user_id == 99 and rows[0].source == "premium_gate"
        assert rows[0].source_feature == "twitch_sync"
        assert rows[0].is_renewal is True
        assert pdb.mark_premium_purchases_digested([rows[0].id]) == 1
        assert pdb.list_undigested_premium_purchases() == []

        assert not prem.is_purchase_renewal(
            pdb, prem.ParsedInvoice(user_id=99, kind="month")
        )
        prem.apply_stars_payment(
            pdb, 99, charge_id="stx_prev", until_unix=10**12, stars_paid=100
        )
        assert prem.is_purchase_renewal(
            pdb, prem.ParsedInvoice(user_id=99, kind="month")
        )
        assert prem.is_purchase_renewal(
            pdb, prem.ParsedInvoice(user_id=99, kind="year")
        )
        assert not prem.is_purchase_renewal(
            pdb, prem.ParsedInvoice(user_id=99, kind="life")
        )
        assert not prem.is_purchase_renewal(
            pdb,
            prem.ParsedInvoice(
                user_id=99, kind="feat", features=("alert_types",)
            ),
        )
        prem.apply_features_payment(
            pdb,
            99,
            feature_ids=["alert_types"],
            charge_id="stx_feat",
            until_unix=10**12,
            stars_paid=50,
        )
        assert prem.is_purchase_renewal(
            pdb,
            prem.ParsedInvoice(
                user_id=99, kind="feat", features=("alert_types",)
            ),
        )
        # Expired feature key still counts as renewal.
        prem.apply_features_payment(
            pdb,
            99,
            feature_ids=["alert_types"],
            charge_id="stx_feat2",
            until_unix=1,
            stars_paid=50,
        )
        assert "alert_types" in prem.get_status(pdb, 99).features
        assert prem.is_purchase_renewal(
            pdb,
            prem.ParsedInvoice(
                user_id=99, kind="feat", features=("alert_types",)
            ),
        )

    from handlers.monitoring import _format_premium_purchase_line
    from db.models import PremiumPurchase as PP

    until_ok = int(datetime.now(timezone.utc).timestamp()) + 30 * 86400
    line = _format_premium_purchase_line(
        "ru",
        PP(
            id=1,
            user_id=99,
            charge_id="c",
            kind="month",
            stars=100,
            features="",
            until_unix=until_ok,
            source="menu",
            source_feature="",
            paid_at="2026-01-01",
            is_renewal=False,
        ),
    )
    assert "99" in line and "100" in line and "menu" in line
    assert "новая" in line
    renew_line = _format_premium_purchase_line(
        "ru",
        PP(
            id=2,
            user_id=99,
            charge_id="c2",
            kind="month",
            stars=100,
            features="",
            until_unix=until_ok,
            source="menu",
            source_feature="",
            paid_at="2026-01-02",
            is_renewal=True,
        ),
    )
    assert "продление" in renew_line
    gift_line = _format_premium_purchase_line(
        "ru",
        PP(
            id=3,
            user_id=99,
            charge_id="c3",
            kind="gift_month",
            stars=100,
            features="",
            until_unix=0,
            source="toggle_sub",
            source_feature="alert_types",
            paid_at="2026-01-03",
            is_renewal=False,
        ),
    )
    assert "подарок: месяц" in gift_line
    assert "до активации" in gift_line
    assert "Инвайт-ссылки" not in gift_line
    assert "бессрочно" not in gift_line
    assert tr(
        "daily_premium_purchases",
        "ru",
        count=1,
        new_count=1,
        renew_count=0,
        lines=line,
    )
    assert tr(
        "daily_premium_purchases",
        "en",
        count=1,
        new_count=0,
        renew_count=1,
        lines=renew_line,
    )

    with tempfile.TemporaryDirectory() as gift_tmp:
        gdb = SqliteDatabase(Path(gift_tmp) / "gift.db")
        gdb.upsert_user(501)
        gdb.upsert_user(502)
        gift = gdb.create_premium_gift(
            buyer_id=501, kind="month", charge_id="stx_gift_1", stars=100
        )
        assert gift.status == "pending" and gift.token
        assert gdb.create_premium_gift(
            buyer_id=501, kind="month", charge_id="stx_gift_1", stars=100
        ).token == gift.token
        gdb.update_premium_gift_customize(gift.token, message="hi")
        gdb.update_premium_gift_customize(gift.token, image_file_id="fileABC")
        ready = gdb.mark_premium_gift_ready(gift.token)
        assert ready is not None and ready.status == "ready"
        assert ready.message == "hi" and ready.image_file_id == "fileABC"
        assert gdb.find_premium_gift_by_charge("stx_gift_1") is not None
        assert gdb.find_user_id_by_premium_charge("stx_gift_1") == 501
        result = prem.apply_gift_redeem(gdb, gift.token, 502)
        assert result is not None
        claimed, until = result
        assert claimed.status == "redeemed" and claimed.recipient_id == 502
        assert until > int(datetime.now(timezone.utc).timestamp())
        st = prem.get_status(gdb, 502)
        assert st.stars_active and st.stars_canceled
        assert st.stars_charge_id == "stx_gift_1"
        assert gdb.redeem_premium_gift(gift.token, 503, until_unix=1) is None
        revoked = prem.revoke_premium_for_charge(gdb, 501, "stx_gift_1")
        assert any(x.startswith("gift") for x in revoked)
        assert not prem.get_status(gdb, 502).stars_active
        life = gdb.create_premium_gift(
            buyer_id=501, kind="life", charge_id="stx_gift_life", stars=2000
        )
        gdb.mark_premium_gift_ready(life.token)
        life_res = prem.apply_gift_redeem(gdb, life.token, 502)
        assert life_res is not None
        assert prem.get_status(gdb, 502).permanent
        prem.revoke_premium_for_charge(gdb, 501, "stx_gift_life")
        assert not prem.get_status(gdb, 502).permanent

    # Free Premium via channel/group attribution label.
    with tempfile.TemporaryDirectory() as label_tmp:
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from i18n import (
            premium_actions_keyboard,
            premium_get_free_keyboard,
            premium_label_keyboard,
        )

        ldb = SqliteDatabase(Path(label_tmp) / "label.db")
        ldb.upsert_user(9001)
        assert not ldb.is_premium_label_enabled(9001)
        ldb.set_premium_label_enabled(9001, True)
        assert ldb.is_premium_label_enabled(9001)
        assert ldb.list_users_with_premium_label_enabled() == [9001]
        ldb.set_premium_label_enabled(9001, False)
        assert not ldb.is_premium_label_enabled(9001)

        tg_mark = prem.premium_label_suffix("channel", lang="ru")
        assert "@twitchbot_game" in tg_mark or "twitchbot_game" in tg_mark
        web_mark = prem.premium_label_suffix("discord", lang="en")
        assert "twitchbot.games" in web_mark
        assert prem.append_premium_label_mark(
            "hello", ldb, 9001, "channel", lang="en"
        ) == "hello"
        ldb.set_premium_label_enabled(9001, True)
        labeled = prem.append_premium_label_mark(
            "hello", ldb, 9001, "channel", lang="ru"
        )
        assert labeled.startswith("hello") and tg_mark in labeled
        # Idempotent append.
        assert prem.append_premium_label_mark(
            labeled, ldb, 9001, "channel", lang="ru"
        ) == labeled

        actions = premium_actions_keyboard("ru", user_id=9001)
        cbs = [
            b.callback_data
            for row in actions.inline_keyboard
            for b in row
            if b.callback_data
        ]
        assert "premium:get_free" in cbs
        assert "premium:marfapr" not in cbs
        free_kb = premium_get_free_keyboard("ru")
        free_cbs = [
            b.callback_data
            for row in free_kb.inline_keyboard
            for b in row
            if b.callback_data
        ]
        assert "premium:label" in free_cbs and "premium:marfapr" in free_cbs
        off_kb = premium_label_keyboard("ru", enabled=False)
        assert any(
            "⬜️" in (b.text or "") for row in off_kb.inline_keyboard for b in row
        )
        on_kb = premium_label_keyboard("ru", enabled=True)
        assert any(
            "✅" in (b.text or "") for row in on_kb.inline_keyboard for b in row
        )

        chat_id = -100500
        sub_id = ldb.add_subscription(
            owner_id=9001,
            twitch_username="labelstreamer",
            twitch_user_id="lbl1",
            message_template="live",
            dest_type="channel",
            chat_id=chat_id,
            thread_id=None,
            enabled=True,
        )
        bot = MagicMock()
        bot.get_chat_member_count = AsyncMock(return_value=600)
        bot.get_chat_member = AsyncMock(side_effect=RuntimeError("skip free-chat"))

        async def _run_label_checks() -> None:
            prem.clear_premium_label_cond_cache()
            # No deliveries yet → conditions fail.
            assert not await prem.premium_label_conditions_ok(
                bot, ldb, 9001, use_cache=False
            )
            ldb.add_alert_delivery_log(
                9001,
                subscription_id=sub_id,
                dest_type="channel",
                chat_id=chat_id,
                twitch_username="labelstreamer",
            )
            prem.clear_premium_label_cond_cache()
            assert await prem.premium_label_conditions_ok(
                bot, ldb, 9001, use_cache=False
            )
            ldb.set_premium_label_enabled(9001, True)
            assert await prem.is_premium_label_entitled(bot, ldb, 9001)
            assert await prem.has_premium(bot, ldb, 9001)
            # Drop below size threshold → revoke clears flag.
            bot.get_chat_member_count = AsyncMock(return_value=100)
            prem.clear_chat_member_count_cache(chat_id)
            prem.clear_premium_label_cond_cache(9001)
            # Avoid FREE_CHAT_ID getChatMember on a bare MagicMock.
            bot.get_chat_member = AsyncMock(side_effect=RuntimeError("skip"))
            lost = await prem.revoke_stale_premium_labels(bot, ldb)
            assert 9001 in lost
            assert not ldb.is_premium_label_enabled(9001)

        asyncio.run(_run_label_checks())

    # Silent manual-template notice: other opt-in, enabled, no stream alert yet.
    with tempfile.TemporaryDirectory() as notice_tmp:
        ndb = SqliteDatabase(Path(notice_tmp) / "notice.db")
        silent_id = ndb.add_subscription(
            owner_id=11,
            twitch_username="silentchan",
            twitch_user_id="s1",
            message_template="",
            dest_type="channel",
            chat_id=-10011,
            thread_id=None,
            enabled=True,
            manual_template=True,
        )
        posted_id = ndb.add_subscription(
            owner_id=12,
            twitch_username="postedchan",
            twitch_user_id="s2",
            message_template="hi",
            dest_type="dm",
            chat_id=12,
            thread_id=None,
            enabled=True,
            manual_template=True,
        )
        ndb.add_alert_history(
            12,
            subscription_id=posted_id,
            twitch_username="postedchan",
            alert_type="live",
        )
        opted_out_id = ndb.add_subscription(
            owner_id=13,
            twitch_username="optout",
            twitch_user_id="s3",
            message_template="",
            dest_type="dm",
            chat_id=13,
            thread_id=None,
            enabled=True,
            manual_template=True,
        )
        ndb.upsert_user(13)
        ndb.set_receive_other_updates(13, False)
        paused_id = ndb.add_subscription(
            owner_id=14,
            twitch_username="pausedchan",
            twitch_user_id="s4",
            message_template="",
            dest_type="dm",
            chat_id=14,
            thread_id=None,
            enabled=False,
            manual_template=True,
        )
        found = {sub.id for sub in ndb.list_silent_manual_template_subs()}
        assert silent_id in found
        assert posted_id not in found
        assert opted_out_id not in found
        assert paused_id not in found
        from i18n import manual_template_notice_keyboard

        one = manual_template_notice_keyboard(
            "ru", broadcast_id=7, buttons=[(silent_id, "#1 silentchan")]
        )
        assert one.inline_keyboard[0][0].text == "Настроить шаблон"
        assert one.inline_keyboard[0][0].callback_data == f"mtfix:{silent_id}"
        many = manual_template_notice_keyboard(
            "ru",
            broadcast_id=7,
            buttons=[(silent_id, "#1 silentchan"), (posted_id, "#2 postedchan")],
        )
        assert many.inline_keyboard[0][0].text == "#1 silentchan"
        assert many.inline_keyboard[1][0].text == "#2 postedchan"
