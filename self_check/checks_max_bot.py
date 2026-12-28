"""Self-check: Max thin bot tables, ingest HMAC, subscribe bootstrap (mocked)."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from db.sqlite import SqliteDatabase
from outbound_webhook import SIGNATURE_HEADER, DELIVERY_ID_HEADER, sign_body
from token_crypto import encrypt_secret


def run() -> None:
    _check_ca_bundle()
    _check_max_egress_isolation()
    _check_max_autopick()
    _check_max_health_probe_defers_autopick()
    _check_crud_and_ingest()
    _check_failed_ingest_retry()
    _check_dialog_suspended()
    _check_bootstrap_subscribe()
    _check_bootstrap_deferred_startup()
    _check_help_and_commands_payload()
    _check_payload_plain_text_no_redos()
    _check_max_text_formatting()
    _check_parse_ingest_path()
    _check_onboard_menu_and_callbacks()
    _check_image_upload_fallback()
    _check_pin_message_helpers()
    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "max_link.db")
        _check_resolve_link_code(db)
        _check_chat_destination_and_permissions(db)
        _check_official_channel_pin(db)


def _check_image_upload_fallback() -> None:
    import max_api
    import max_bot

    assert max_api.is_image_upload_error(
        max_api.MaxApiError("Failed to upload image", status_code=400)
    )
    assert max_api.is_image_upload_error(
        max_api.MaxApiError("x", code="attachment.not.ready")
    )
    assert not max_api.is_image_upload_error(
        max_api.MaxApiError("unauthorized", status_code=401)
    )
    assert max_api._extract_upload_token(
        {"photos": {"abc": {"token": "tok-1"}}}
    ) == "tok-1"

    # Image downloads are limited to the CDNs the bot produces (no SSRF).
    assert max_api._trusted_image_url(
        "https://static-cdn.jtvnw.net/ttv-boxart/1-144x192.jpg?t=1"
    ) == "https://static-cdn.jtvnw.net/ttv-boxart/1-144x192.jpg?t=1"
    assert max_api._trusted_image_url("https://images.igdb.com/igdb/image/upload/t_cover_big/x.jpg")
    for blocked in (
        "http://static-cdn.jtvnw.net/x.jpg",
        "https://evil.example/x.jpg",
        "https://static-cdn.jtvnw.net@127.0.0.1/x.jpg",
        "https://static-cdn.jtvnw.net.evil.example/x.jpg",
        "https://127.0.0.1/x.jpg",
        "https://static-cdn.jtvnw.net:8443/x.jpg",
    ):
        assert max_api._trusted_image_url(blocked) is None, blocked
    try:
        max_api._download_image_to_temp("https://evil.example/x.jpg")
        raise AssertionError("expected MaxApiError")
    except max_api.MaxApiError:
        pass

    # Temp file must be gone after success and after failure.
    import os
    import tempfile
    from pathlib import Path

    created: list[Path] = []

    def _fake_download_track(url, *, session=None):
        fd, name = tempfile.mkstemp(prefix="max_alert_img_", suffix=".jpg")
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"jpeg-bytes")
        p = Path(name)
        created.append(p)
        return p

    with (
        patch.object(
            max_api, "_download_image_to_temp", side_effect=_fake_download_track
        ),
        patch.object(max_api, "upload_image_file", return_value="tok-ok"),
    ):
        assert max_api.upload_image_from_url("https://cdn.example/a.jpg") == "tok-ok"
    with (
        patch.object(
            max_api, "_download_image_to_temp", side_effect=_fake_download_track
        ),
        patch.object(
            max_api,
            "upload_image_file",
            side_effect=max_api.MaxApiError("upload boom"),
        ),
    ):
        try:
            max_api.upload_image_from_url("https://cdn.example/b.jpg")
            raise AssertionError("expected MaxApiError")
        except max_api.MaxApiError:
            pass
    assert len(created) == 2 and all(not p.exists() for p in created)

    class _Dest:
        kind = "dm"
        max_user_id = 99
        chat_id = None

    calls: list[dict] = []

    def _send(**kwargs):
        calls.append(kwargs)
        if any(
            a.get("type") == "image"
            for a in (kwargs.get("attachments") or [])
        ):
            raise max_api.MaxApiError(
                "Failed to upload image", status_code=400
            )
        return {"ok": True}

    with (
        patch.object(max_bot, "ensure_max_ready_for_send", return_value=True),
        patch.object(max_bot.max_api, "send_message", side_effect=_send),
        patch.object(
            max_bot.max_api,
            "upload_image_from_url",
            side_effect=max_api.MaxApiError("skip upload"),
        ),
    ):
        dropped = max_bot.deliver_alert_to_destination(
            _Dest(),
            {
                "text": "hi",
                "text_format": "plain",
                "photo_url": "https://cdn.example/cover.jpg",
                "buttons": [{"text": "Open", "url": "https://twitch.tv/x"}],
            },
        )
    assert dropped is True
    assert len(calls) == 2
    assert any(a.get("type") == "image" for a in (calls[0].get("attachments") or []))
    assert all(a.get("type") != "image" for a in (calls[1].get("attachments") or []))
    assert any(
        a.get("type") == "inline_keyboard"
        for a in (calls[1].get("attachments") or [])
    )


def _check_max_egress_isolation() -> None:
    """MAX must never be contacted directly from this server (fail closed)."""
    import os
    from unittest.mock import MagicMock

    import max_api

    # No proxy → no socket at all, and no credential leak in the error.
    # Clear AUTOPICK too: a loaded .env with MAX_PROXY_AUTOPICK=1 would
    # otherwise make egress look configured.
    with patch.dict(
        os.environ, {"MAX_PROXY_URL": "", "MAX_PROXY_AUTOPICK": "0"}
    ):
        assert max_api.egress_configured() is False
        session = MagicMock()
        try:
            max_api.get_me(token="t", session=session)
            raise AssertionError("expected egress MaxApiError")
        except max_api.MaxApiError as exc:
            assert exc.code == "egress_not_configured"
        assert not session.request.called

    # Invalid proxies are refused; socks5 (local DNS) too. Secrets stay hidden.
    for bad_proxy in (
        "ftp://proxy.example:21",
        "socks5://user:pass@proxy.example:1080",
        "socks5h://:1080",
        "not-a-url",
    ):
        with patch.dict(
            os.environ,
            {"MAX_PROXY_URL": bad_proxy, "MAX_PROXY_AUTOPICK": "0"},
        ):
            assert max_api.egress_configured() is False, bad_proxy
            try:
                max_api._validated_proxy()
                raise AssertionError("expected proxy MaxApiError")
            except max_api.MaxApiError as exc:
                assert "pass" not in str(exc) and bad_proxy not in str(exc)

    proxy = "socks5h://user:pass@proxy.example:1080"
    with patch.dict(os.environ, {"MAX_PROXY_URL": proxy}):
        assert max_api.egress_configured() is True
        # Redirects from MAX are refused, not followed to an unseen host.
        session = MagicMock()
        session.request.return_value = MagicMock(status_code=302, json=lambda: {})
        try:
            max_api.get_me(token="t", session=session)
            raise AssertionError("expected redirect MaxApiError")
        except max_api.MaxApiError as exc:
            assert exc.code == "redirect"
        assert session.request.call_args.kwargs["allow_redirects"] is False
        assert session.request.call_args.kwargs["proxies"]["https"] == proxy

    # Hardened default session: no env proxies, no cookies, generic UA.
    http = max_api._http()
    assert http.trust_env is False
    assert http.headers.get("User-Agent") == max_api._USER_AGENT
    assert "python-requests" not in str(http.headers.get("User-Agent"))
    assert http.cookies._policy.set_ok(MagicMock(), MagicMock()) is False

    # Upload targets: only *.max.ru https:443 may receive our Authorization.
    assert (
        max_api._validated_upload_url("https://uploads.max.ru/abc?x=1")
        == "https://uploads.max.ru/abc?x=1"
    )
    for bad_url in (
        "http://uploads.max.ru/abc",
        "https://evil.example/abc",
        "https://max.ru.evil.example/abc",
        "https://user@uploads.max.ru/abc",
        "https://uploads.max.ru:8443/abc",
        "https://127.0.0.1/abc",
    ):
        try:
            max_api._validated_upload_url(bad_url)
            raise AssertionError(f"expected upload_url rejection: {bad_url}")
        except max_api.MaxApiError as exc:
            assert exc.code == "upload_url"

    # Dedicated inbound relay overrides the main origin for MAX, when set.
    import max_bot

    with patch(
        "config.MAX_WEBHOOK_URL", "https://hooks.example.com/hooks/max/updates"
    ):
        assert (
            max_bot.updates_callback_url()
            == "https://hooks.example.com/hooks/max/updates"
        )
    with patch("config.MAX_WEBHOOK_URL", ""), patch(
        "config.PUBLIC_BASE_URL", "https://twitchbot.games"
    ):
        assert (
            max_bot.updates_callback_url()
            == "https://twitchbot.games/hooks/max/updates"
        )

    # Bootstrap is fail-closed too: no proxy → MAX API is never called.

    with patch.dict(
        os.environ,
        {
            "MAX_PROXY_URL": "",
            "MAX_PROXY_AUTOPICK": "0",
            "MAX_BOT_TOKEN": "tok",
        },
    ), patch("config.MAX_BOT_TOKEN", "tok"), patch.object(
        max_bot.max_api, "list_subscriptions", return_value=[]
    ) as listing:
        assert max_bot.bootstrap_max_subscription() is False
        assert not listing.called


def _check_max_autopick() -> None:
    """Autopick: parse/validate lists, pick fastest MAX-live, rotate dead."""
    import os
    from unittest.mock import MagicMock

    import max_api

    # Candidate hygiene: public IP literals only, no internal targets.
    parsed = max_api._parse_proxy_list(
        "45.155.204.10:1080\n127.0.0.1:1080\n10.0.0.5:8080\n"
        "socks5://193.142.146.90:1080\nnot-an-ip:1\n45.155.204.10:99999\n",
        "socks5h",
    )
    assert parsed == [
        "socks5h://45.155.204.10:1080",
        "socks5h://193.142.146.90:1080",
    ], parsed

    max_api._reset_autopick_for_tests()
    proxies = ["socks5h://45.155.204.10:1080", "socks5h://193.142.146.90:1080"]
    env = {"MAX_PROXY_URL": "", "MAX_PROXY_AUTOPICK": "1"}
    with patch.dict(os.environ, env):
        assert max_api.egress_configured() is True
        with (
            patch.object(
                max_api, "_fetch_candidates", return_value=proxies
            ) as fetch,
            patch.object(
                max_api,
                "_probe_candidate",
                side_effect=lambda u: (
                    u,
                    0.30 if u == proxies[0] else 0.12,
                ),
            ),
        ):
            # Fastest MAX-live candidate wins and is cached (no re-fetch).
            assert max_api._current_proxy() == proxies[1]
            assert max_api._current_proxy() == proxies[1]
            assert fetch.call_count == 1

        # Requests actually leave via the picked proxy.
        session = MagicMock()
        session.request.return_value = MagicMock(
            status_code=200, json=lambda: {"user_id": 1}
        )
        assert max_api.get_me(token="t", session=session).get("user_id") == 1
        assert session.request.call_args.kwargs["proxies"] == {
            "http": proxies[1],
            "https": proxies[1],
        }

        # A dead pick is dropped; the next call re-picks.
        max_api._invalidate_autopick(proxies[1])
        with (
            patch.object(
                max_api, "_fetch_candidates", return_value=proxies
            ),
            patch.object(
                max_api,
                "_probe_candidate",
                side_effect=lambda u: (u, 0.05),
            ),
        ):
            assert max_api._current_proxy() == proxies[0]

        # No live candidate → fail closed (egress error, no socket).
        max_api._reset_autopick_for_tests()
        with (
            patch.object(
                max_api, "_fetch_candidates", return_value=proxies
            ),
            patch.object(
                max_api,
                "_probe_candidate",
                side_effect=lambda u: (u, None),
            ),
        ):
            try:
                max_api._current_proxy()
                raise AssertionError("expected autopick_empty")
            except max_api.MaxApiError as exc:
                assert exc.code == "autopick_empty"

    # Static proxy always wins over autopick; autopick off → fail closed.
    max_api._reset_autopick_for_tests()
    with patch.dict(
        os.environ,
        {
            "MAX_PROXY_URL": "socks5h://proxy.example:1080",
            "MAX_PROXY_AUTOPICK": "1",
        },
    ):
        assert max_api._current_proxy() == "socks5h://proxy.example:1080"
    with patch.dict(
        os.environ, {"MAX_PROXY_URL": "", "MAX_PROXY_AUTOPICK": "0"}
    ):
        assert max_api.egress_configured() is False


def _check_ca_bundle() -> None:
    from pathlib import Path

    import max_api

    root = Path(max_api.__file__).resolve().parent / "certs" / "russian_trusted_root_ca.pem"
    assert root.is_file(), f"missing {root}"
    text = root.read_text(encoding="utf-8")
    assert "BEGIN CERTIFICATE" in text
    verify = max_api._tls_verify()
    assert isinstance(verify, str) and Path(verify).is_file()



def _check_crud_and_ingest() -> None:
    import max_bot
    from outbound_webhook import generate_secret

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "max.db")
        max_bot.configure(db)
        user = db.upsert_max_user(42, username="alice", lang="ru")
        assert user.max_user_id == 42
        assert db.get_max_user(42) is not None

        plain = generate_secret()
        dest = db.create_max_destination(
            42,
            kind="dm",
            public_id="pubTestId123456",
            webhook_secret=encrypt_secret(plain),
        )
        assert db.get_max_dm_destination(42) is not None
        assert db.get_max_destination_by_public_id("pubTestId123456") is not None

        code = db.create_max_link_code(
            code="ABCD1234",
            max_user_id=42,
            dest_id=dest.id,
            expires_at="2099-01-01T00:00:00+00:00",
        )
        assert db.get_max_link_code("ABCD1234") is not None
        assert code.dest_id == dest.id

        payload = {
            "schema_version": 1,
            "delivery_id": "deliv-1",
            "text": "<b>hi</b>",
            "text_format": "html",
            "buttons": [{"text": "Open", "url": "https://twitch.tv/x"}],
        }
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        sig = sign_body(raw, plain)
        headers = {SIGNATURE_HEADER: sig, DELIVERY_ID_HEADER: "deliv-1"}

        with (
            patch.object(max_bot, "ensure_max_ready_for_send", return_value=True),
            patch.object(max_bot.max_api, "send_message", return_value={"ok": True}) as send,
        ):
            status, body = max_bot.handle_ingest_post(
                "pubTestId123456", headers=headers, body=raw
            )
            assert status == 200
            assert send.called
            sent_text = send.call_args.kwargs.get("text") or send.call_args[1].get("text")
            if sent_text is None and send.call_args.args:
                # keyword-only API
                sent_text = send.call_args.kwargs["text"]
            assert "hi" in (sent_text or "")
            assert "<b>" in (sent_text or "")
            assert send.call_args.kwargs.get("text_format") == "html"
            # MAX itself must not fetch link previews from alert text.
            assert send.call_args.kwargs.get("disable_link_preview") is True

        # Idempotent second delivery
        with (
            patch.object(max_bot, "ensure_max_ready_for_send", return_value=True),
            patch.object(max_bot.max_api, "send_message", return_value={"ok": True}) as send2,
        ):
            status2, _ = max_bot.handle_ingest_post(
                "pubTestId123456", headers=headers, body=raw
            )
            assert status2 == 200
            assert not send2.called

        # Bad signature
        bad_headers = {SIGNATURE_HEADER: "sha256=deadbeef", DELIVERY_ID_HEADER: "deliv-2"}
        status3, _ = max_bot.handle_ingest_post(
            "pubTestId123456", headers=bad_headers, body=raw
        )
        assert status3 == 401

        # Updates: unauthorized without secret
        test_updates_secret = "maxupd_" + ("x" * 24)
        with patch.object(max_bot, "updates_secret", return_value=test_updates_secret):
            st, _ = max_bot.handle_updates_post(
                headers={"X-Max-Bot-Api-Secret": "wrong"},
                body=b"{}",
            )
            assert st == 401

            with patch.object(max_bot, "_onboard_user") as onboard:
                body_u = json.dumps(
                    {
                        "update_type": "bot_started",
                        "user": {"user_id": 99, "username": "bob"},
                        "user_locale": "en",
                    }
                ).encode("utf-8")
                st2, _ = max_bot.handle_updates_post(
                    headers={"X-Max-Bot-Api-Secret": test_updates_secret},
                    body=body_u,
                )
                assert st2 == 200
                assert onboard.called


def _check_max_health_probe_defers_autopick() -> None:
    """PingZen /health/c/max must not scan free proxies or rotate picks."""
    import os
    import time

    import health_probes as probes
    import max_api
    from health_probes import clear_probe_cache_for_tests

    max_api._reset_autopick_for_tests()
    clear_probe_cache_for_tests()
    env = {"MAX_PROXY_URL": "", "MAX_PROXY_AUTOPICK": "1"}
    with (
        patch.dict(os.environ, env),
        patch("config.MAX_BOT_TOKEN", "tok"),
        patch("config.MAX_UPDATES_SECRET", "maxupd_secret"),
        patch.object(max_api, "_picked_proxy") as pick,
        patch.object(max_api, "get_me") as get_me,
    ):
        assert max_api.has_egress_ready() is False
        assert probes._probe_max() == (200, b"ok")
        assert not pick.called
        assert not get_me.called

    # Cached pick: one /me without reproxy thrash; never call _picked_proxy.
    max_api._autopick_cache = ("socks5h://45.155.204.10:1080", time.monotonic())
    clear_probe_cache_for_tests()
    with (
        patch.dict(os.environ, env),
        patch("config.MAX_BOT_TOKEN", "tok"),
        patch("config.MAX_UPDATES_SECRET", "maxupd_secret"),
        patch.object(max_api, "_picked_proxy") as pick,
        patch.object(max_api, "get_me", return_value={"user_id": 1}) as get_me,
    ):
        assert max_api.has_egress_ready() is True
        assert probes._probe_max() == (200, b"ok")
        assert not pick.called
        assert get_me.call_count == 1
        assert get_me.call_args.kwargs.get("reproxy") is False

    # Dead cached pick → net, and invalidate leaves the next probe deferred.
    clear_probe_cache_for_tests()
    with (
        patch.dict(os.environ, env),
        patch("config.MAX_BOT_TOKEN", "tok"),
        patch("config.MAX_UPDATES_SECRET", "maxupd_secret"),
        patch.object(
            max_api,
            "get_me",
            side_effect=max_api.MaxApiError(
                "network error (ProxyError)", code="network"
            ),
        ),
    ):
        assert probes._probe_max() == (503, b"net")
    max_api._reset_autopick_for_tests()


def _check_bootstrap_deferred_startup() -> None:
    """Startup must not probe proxies; bootstrap runs at first send."""
    import os

    import max_bot

    max_bot._reset_max_ready_for_tests()
    # Autopick-only egress + startup mode: no MAX API calls at all.
    with patch.dict(
        os.environ, {"MAX_PROXY_URL": "", "MAX_PROXY_AUTOPICK": "1"}
    ), patch("config.MAX_BOT_TOKEN", "tok"), patch(
        "config.MAX_PROXY_URL", ""
    ), patch.object(
        max_bot.max_api, "set_my_commands", return_value={}
    ) as cmds, patch.object(
        max_bot.max_api, "list_subscriptions", return_value=[]
    ) as listing:
        assert (
            max_bot.bootstrap_max_subscription(allow_autopick_probe=False)
            is False
        )
        assert not cmds.called and not listing.called
        # First send readiness runs the bootstrap exactly once.
        with patch.object(
            max_bot, "bootstrap_max_subscription", return_value=True
        ) as boot:
            assert max_bot.ensure_max_ready_for_send() is True
            assert max_bot.ensure_max_ready_for_send() is True
            assert boot.call_count == 1
    max_bot._reset_max_ready_for_tests()
    # _throttled_send ensures readiness before hitting the MAX API.
    with patch.object(
        max_bot, "ensure_max_ready_for_send", return_value=True
    ) as ready, patch.object(
        max_bot.max_api, "send_message", return_value={"ok": True}
    ):
        max_bot._throttled_send(user_id=1, chat_id=None, text="hi")
        assert ready.called


def _check_failed_ingest_retry() -> None:
    import max_api
    import max_bot
    from outbound_webhook import generate_secret

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "max_retry.db")
        max_bot.configure(db)
        plain = generate_secret()
        db.create_max_destination(
            42,
            kind="dm",
            public_id="pubTestId123456",
            webhook_secret=encrypt_secret(plain),
        )

        for delivery_id, failure, expected_status in (
            (
                "deliv-rate-limit",
                max_api.MaxApiError("limited", status_code=429),
                429,
            ),
            ("deliv-error", RuntimeError("send failed"), 500),
        ):
            payload = {
                "schema_version": 1,
                "delivery_id": delivery_id,
                "text": "hi",
                "text_format": "plain",
            }
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers = {
                SIGNATURE_HEADER: sign_body(raw, plain),
                DELIVERY_ID_HEADER: delivery_id,
            }
            with patch.object(
                max_bot,
                "deliver_alert_to_destination",
                side_effect=[failure, False],
            ) as deliver:
                first_status, _ = max_bot.handle_ingest_post(
                    "pubTestId123456", headers=headers, body=raw
                )
                assert first_status == expected_status
                assert not db.has_max_delivery(delivery_id)

                retry_status, _ = max_bot.handle_ingest_post(
                    "pubTestId123456", headers=headers, body=raw
                )
                assert retry_status == 200
                assert deliver.call_count == 2
                assert db.has_max_delivery(delivery_id)

            with patch.object(
                max_bot, "deliver_alert_to_destination", return_value=False
            ) as duplicate:
                duplicate_status, _ = max_bot.handle_ingest_post(
                    "pubTestId123456", headers=headers, body=raw
                )
                assert duplicate_status == 200
                assert not duplicate.called


def _check_dialog_suspended() -> None:
    """MAX error.dialog.suspended (user stopped the bot) is terminal, not an error."""
    import max_api
    import max_bot
    from outbound_webhook import generate_secret

    suspended = max_api.MaxApiError(
        "Key: error.dialog.suspended, args: [19472079,]",
        status_code=403,
        code="error.dialog.suspended",
    )
    assert max_bot._is_dialog_suspended(suspended)
    assert max_bot._is_dialog_suspended(
        max_api.MaxApiError("Key: error.dialog.suspended, args: [1,]")
    )
    assert not max_bot._is_dialog_suspended(
        max_api.MaxApiError("unauthorized", status_code=401)
    )

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "max_susp.db")
        max_bot.configure(db)
        plain = generate_secret()
        db.create_max_destination(
            42,
            kind="dm",
            public_id="pubSuspended01",
            webhook_secret=encrypt_secret(plain),
        )
        payload = {
            "schema_version": 1,
            "delivery_id": "deliv-susp",
            "text": "hi",
            "text_format": "plain",
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            SIGNATURE_HEADER: sign_body(raw, plain),
            DELIVERY_ID_HEADER: "deliv-susp",
        }
        with patch.object(
            max_bot,
            "deliver_alert_to_destination",
            side_effect=suspended,
        ):
            status, _ = max_bot.handle_ingest_post(
                "pubSuspended01", headers=headers, body=raw
            )
        # Terminal: 200 and the delivery stays marked — no webhook retries.
        assert status == 200
        assert db.has_max_delivery("deliv-susp")

        secret = "maxupd_" + ("z" * 24)
        body_u = json.dumps(
            {
                "update_type": "bot_started",
                "user": {"user_id": 99, "username": "bob"},
                "user_locale": "en",
            }
        ).encode("utf-8")
        with (
            patch.object(max_bot, "updates_secret", return_value=secret),
            patch.object(
                max_bot,
                "_throttled_send",
                side_effect=suspended,
            ),
        ):
            st, _ = max_bot.handle_updates_post(
                headers={"X-Max-Bot-Api-Secret": secret},
                body=body_u,
            )
        assert st == 200


def _check_bootstrap_subscribe() -> None:
    import max_bot

    with patch.object(max_bot, "updates_callback_url", return_value="https://twitchbot.games/hooks/max/updates"):
        with patch.object(max_bot, "updates_secret", return_value="maxupd_" + ("y" * 24)):
            with patch.dict(
                "os.environ",
                {
                    "MAX_BOT_TOKEN": "tok",
                    "MAX_PROXY_URL": "socks5h://proxy.example:1080",
                },
            ):
                with patch("config.MAX_BOT_TOKEN", "tok"):
                    with patch.object(
                        max_bot.max_api, "list_subscriptions", return_value=[]
                    ):
                        with patch.object(
                            max_bot.max_api, "subscribe", return_value={"success": True}
                        ) as sub:
                            with patch.object(
                                max_bot.max_api,
                                "set_my_commands",
                                return_value={"commands": []},
                            ) as cmds:
                                assert max_bot.bootstrap_max_subscription() is True
                                assert sub.called
                                assert cmds.called
                                names = [
                                    c["name"] for c in cmds.call_args.args[0]
                                ]
                                assert names == [
                                    "start",
                                    "link",
                                    "list",
                                    "unlink",
                                    "help",
                                ]
                                assert (
                                    sub.call_args.args[0]
                                    == "https://twitchbot.games/hooks/max/updates"
                                )
                                types = sub.call_args.kwargs.get("update_types") or []
                                assert "message_callback" in types
                                assert "comment_created" in types


def _check_help_and_commands_payload() -> None:
    import max_bot

    cmds = max_bot._bot_commands_payload(lang="ru")
    assert [c["name"] for c in cmds] == [
        "start",
        "link",
        "list",
        "unlink",
        "help",
    ]
    assert all(c.get("description") for c in cmds)
    # /help == Telegram «❓ Помощь»: feedback copy + @immarfa + chat + guide links
    with patch("i18n.guide_url", return_value="https://twitchbot.games/guide?lang=ru"):
        help_ru, atts_ru = max_bot._help_screen("ru", user_id=42)
    assert "@immarfa" in help_ru
    assert "themarfa_gaming" in help_ru
    assert "42" in help_ru
    assert "<code>" not in help_ru
    assert "<a " not in help_ru
    assert atts_ru
    link_btns = [
        b
        for att in atts_ru
        for row in (att.get("payload") or {}).get("buttons") or []
        for b in row
        if isinstance(b, dict) and b.get("type") == "link"
    ]
    urls = [str(b.get("url") or "") for b in link_btns]
    labels = [str(b.get("text") or "") for b in link_btns]
    assert any("t.me/immarfa" in u for u in urls)
    assert any("t.me/themarfa_gaming" in u for u in urls)
    assert any("@themarfa_gaming" in lab for lab in labels)
    assert any("guide" in u for u in urls)
    # Max is RU-only even if caller passes another locale.
    help_en, _ = max_bot._help_screen("en", user_id=1)
    assert "разработчику" in help_en.lower() or "@immarfa" in help_en
    assert "themarfa_gaming" in help_en
    from i18n import t as tr

    mid = max_bot._welcome_community_line()
    assert "max.ru/channel_twitchbot" in mid
    assert "t.me/themarfa_gaming" not in mid
    for loc in ("ru", "en", "uk", "it", "es"):
        assert max_bot._normalize_lang(loc) == "ru"
        start_text, start_atts = max_bot._menu_start(loc)
        assert mid in start_text
        assert "Выберите" in start_text
        start_links = [
            b
            for att in (start_atts or [])
            for row in (att.get("payload") or {}).get("buttons") or []
            for b in row
            if isinstance(b, dict) and b.get("type") == "link"
        ]
        assert any(
            "max.ru/channel_twitchbot" in str(b.get("url") or "")
            for b in start_links
        ), loc
        assert not any(
            "t.me/themarfa_gaming" in str(b.get("url") or "") for b in start_links
        ), loc


def _check_max_text_formatting() -> None:
    """Admin broadcasts and user alerts must keep MAX html/markdown markup."""
    import max_api
    import max_bot

    converted = max_bot.telegram_html_to_max_html(
        '<b>Hi</b> <i>there</i> <a href="https://twitch.tv/x">link</a>'
        ' <strike>old</strike> <tg-spoiler>secret</tg-spoiler>'
        ' <a href="tg://user?id=1">Ann</a><br>next &amp; more'
    )
    assert converted == (
        '<b>Hi</b> <i>there</i> <a href="https://twitch.tv/x">link</a>'
        " <s>old</s> secret Ann\nnext &amp; more"
    ), converted

    html_text, html_fmt = max_bot._payload_to_max_formatted(
        {"text": "<b>hi</b> &amp; you", "text_format": "html"}
    )
    assert html_fmt == "html"
    assert html_text == "<b>hi</b> &amp; you"

    md_text, md_fmt = max_bot._payload_to_max_formatted(
        {"text": "**bold**", "text_format": "markdown"}
    )
    assert md_fmt == "markdown" and md_text == "**bold**"

    plain_text, plain_fmt = max_bot._payload_to_max_formatted(
        {"text": "just text", "text_format": "plain"}
    )
    assert plain_fmt is None and plain_text == "just text"

    long_html = "<b>" + ("x" * 4100) + "</b>"
    cut_text, cut_fmt = max_bot._payload_to_max_formatted(
        {"text": long_html, "text_format": "html"}
    )
    assert cut_fmt is None
    assert "<" not in cut_text
    assert len(cut_text) <= 4000

    bodies: list[dict] = []

    class _Resp:
        status_code = 200
        content = b'{"ok":true}'
        text = '{"ok":true}'

        def json(self):
            return {"ok": True}

    def _fake_request(method, url, **kwargs):
        bodies.append(kwargs.get("json") or {})
        return _Resp()

    with (
        patch.object(max_api, "_request", side_effect=_fake_request),
        patch.object(max_api, "_access_token", return_value="tok"),
    ):
        max_api.send_message(text="<b>Hi</b>", user_id=1, text_format="html")
    assert bodies and bodies[0].get("format") == "html"
    assert bodies[0].get("text") == "<b>Hi</b>"

    send_calls: list[dict] = []

    def _send(**kwargs):
        send_calls.append(kwargs)
        return {"message": {"body": {"mid": "mid.fmt"}}}

    with (
        patch.object(max_bot, "ensure_max_ready_for_send"),
        patch.object(max_bot, "_throttled_send", side_effect=_send),
        patch.object(max_bot, "resolve_official_channel_chat_id", return_value=-9001),
    ):
        max_bot.send_to_official_channel("<b>News</b>", text_format="html")
    assert send_calls and send_calls[0]["text"] == "<b>News</b>"
    assert send_calls[0]["text_format"] == "html"


def _check_payload_plain_text_no_redos() -> None:
    """HTML/markdown → plain must stay linear (CodeQL py/polynomial-redos #76/#77)."""
    import max_bot

    html_plain = max_bot._payload_to_plain_text(
        {"text": "<b>hi</b> &amp; you", "text_format": "html"}
    )
    assert html_plain == "hi & you"
    # Many '<' without '>' must not hang (old <[^>]+> ReDoS shape).
    nasty = "<" * 50_000
    assert max_bot._payload_to_plain_text(
        {"text": nasty, "text_format": "html"}
    ) == nasty
    md_plain = max_bot._payload_to_plain_text(
        {"text": "**bold** and *italic* and `code`", "text_format": "markdown"}
    )
    assert md_plain == "bold and italic and code"
    # Long '*'+'a'*n with no closer — old italic regex ReDoS shape; must finish fast.
    star_bomb = "*" + ("a" * 20_000)
    assert (
        max_bot._payload_to_plain_text(
            {"text": star_bomb, "text_format": "markdown"}
        )
        == star_bomb
    )


def _check_onboard_menu_and_callbacks() -> None:
    import max_bot

    assert "message_callback" in max_bot._UPDATE_TYPES
    assert "comment_created" in max_bot._UPDATE_TYPES

    text, atts = max_bot._menu_start("ru")
    assert "Выберите" in text
    assert "Код связи" not in text
    assert "max.ru/channel_twitchbot" in text
    payloads = {
        b.get("payload")
        for att in atts
        for row in (att.get("payload") or {}).get("buttons") or []
        for b in row
        if isinstance(b, dict)
    }
    assert max_bot._CB_HAVE in payloads
    assert max_bot._CB_NEW in payloads

    new_text, new_atts = max_bot._menu_new("ru")
    assert "Telegram" in new_text
    assert any(
        b.get("type") == "link"
        for att in new_atts
        for row in (att.get("payload") or {}).get("buttons") or []
        for b in row
        if isinstance(b, dict)
    )

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "max_onboard.db")
        max_bot.configure(db)

        with patch.object(
            max_bot.max_api, "send_message", return_value={"ok": True}
        ) as send:
            max_bot._onboard_user({"user_id": 77, "username": "neo"}, locale="ru")
            assert send.called
            kwargs = send.call_args.kwargs
            assert "attachments" in kwargs
            assert db.get_max_dm_destination(77) is None

        with patch.object(
            max_bot.max_api, "answer_callback", return_value={"success": True}
        ) as ans:
            max_bot._on_message_callback(
                {
                    "update_type": "message_callback",
                    "user_locale": "ru",
                    "callback": {
                        "callback_id": "cb-1",
                        "payload": max_bot._CB_HAVE,
                        "user": {"user_id": 77, "username": "neo"},
                    },
                }
            )
            assert ans.called
            msg = ans.call_args.kwargs.get("message") or {}
            assert "код связи" in (msg.get("text") or "").lower()
            assert db.get_max_dm_destination(77) is not None
            assert db.list_max_destinations(77)


def _check_parse_ingest_path() -> None:
    import max_bot

    assert max_bot.parse_ingest_public_id("/hooks/max/d/abc_DEF-12") == "abc_DEF-12"
    assert max_bot.parse_ingest_public_id("/hooks/max/d/bad/extra") is None
    assert max_bot.parse_ingest_public_id("/hooks/max/updates") is None

    with patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"):
        assert (
            max_bot.our_ingest_public_id_from_url(
                "https://twitchbot.games/hooks/max/d/abc_DEF-12"
            )
            == "abc_DEF-12"
        )
        assert (
            max_bot.our_ingest_public_id_from_url(
                "https://evil.example/hooks/max/d/abc_DEF-12"
            )
            is None
        )


def _check_resolve_link_code(db) -> None:
    import max_bot
    from datetime import datetime, timedelta, timezone
    from token_crypto import encrypt_secret

    db.upsert_max_user(4242, username="u", lang="ru")
    dest = db.create_max_destination(
        4242,
        kind="dm",
        chat_id=None,
        public_id="pidLinkCode01",
        webhook_secret=encrypt_secret("secret_ok_link_code_abc"),
        enabled=True,
    )
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    db.create_max_link_code(
        code="ABCD1234",
        max_user_id=4242,
        dest_id=dest.id,
        expires_at=expires,
    )
    got, err, code = max_bot.resolve_link_code(db, "abcd1234")
    assert err is None and got is not None and code == "ABCD1234"
    assert int(got.max_user_id) == 4242

    paste = (
        "Оповещение уже есть в Telegram — привяжем Max как место доставки.\n\n"
        "1. В Telegram откройте оповещение → «Куда отправлять» → «В Max».\n"
        "2. Вставьте этот код связи (ЛС):\n"
        "ABCD1234\n"
        "Действует ~30 мин.\n\n"
        "Группа/канал: добавьте бота туда и напишите /link — код для того чата.\n"
        "Управление: /list · /unlink N"
    )
    assert max_bot.link_code_candidates(paste) == ["ABCD1234"]
    got_paste, err_paste, code_paste = max_bot.resolve_link_code(db, paste)
    assert err_paste is None and got_paste is not None and code_paste == "ABCD1234"

    assert db.consume_max_link_code("ABCD1234") is True
    got2, err2, code2 = max_bot.resolve_link_code(db, "ABCD1234")
    assert got2 is None and err2 == "max_code_used" and code2 == ""


def _check_chat_destination_and_permissions(db) -> None:
    import max_bot
    from token_crypto import encrypt_secret

    db.upsert_max_user(777, username="adder", lang="ru")
    chat = db.create_max_destination(
        777,
        kind="chat",
        chat_id=-100500,
        public_id="pidChatDest01xx",
        webhook_secret=encrypt_secret("secret_ok_chat_dest_xyz"),
        enabled=True,
    )
    assert db.get_max_destination_by_chat_id(-100500) is not None
    uid, cid = max_bot.peer_ids_for_destination(chat)
    assert uid is None and cid == -100500
    assert db.set_max_destination_enabled(chat.id, False) is True
    assert db.get_max_destination_by_chat_id(-100500).enabled is False

    import max_api

    assert max_api.bot_can_post({"is_admin": False}, is_channel=False) is True
    assert (
        max_api.bot_can_post(
            {"is_admin": True, "permissions": ["write"]}, is_channel=True
        )
        is True
    )
    assert (
        max_api.bot_can_post(
            {"is_admin": False, "permissions": []}, is_channel=True
        )
        is False
    )
    assert max_api._chat_path_segment(12345) == "12345"
    assert max_api._chat_path_segment("-100") == "-100"
    assert max_api._chat_path_segment("channel_twitchbot") == "channel_twitchbot"
    assert max_api._chat_path_segment("@channel_twitchbot") == "channel_twitchbot"
    assert (
        max_api._chat_path_segment("https://max.ru/channel_twitchbot")
        == "channel_twitchbot"
    )


def _check_pin_message_helpers() -> None:
    import max_api

    assert max_api.message_mid({"message": {"body": {"mid": "mid.abc"}}}) == "mid.abc"
    assert max_api.message_mid({"body": {"mid": "mid.xyz"}}) == "mid.xyz"
    assert max_api.message_mid({}) == ""
    assert max_api.message_mid(None) == ""

    calls: list[dict] = []

    def _fake_request(method, url, **kwargs):
        calls.append({"method": method, "url": url, **kwargs})

        class _Resp:
            status_code = 200
            text = '{"success":true}'

            def json(self):
                return {"success": True}

        return _Resp()

    with (
        patch.object(max_api, "_request", side_effect=_fake_request),
        patch.object(max_api, "_access_token", return_value="tok"),
    ):
        out = max_api.pin_message(-42, "mid.pin1", notify=False)
        assert out.get("success") is True
        assert calls and calls[0]["method"] == "PUT"
        assert calls[0]["url"].endswith("/chats/-42/pin")
        assert calls[0]["json"] == {"message_id": "mid.pin1", "notify": False}


def _check_official_channel_pin(db: SqliteDatabase) -> None:
    import max_bot

    db.set_max_official_channel_chat_id(-9001, link="channel_twitchbot")
    send_calls: list[dict] = []
    pin_calls: list[tuple] = []

    def _send(**kwargs):
        send_calls.append(kwargs)
        return {"message": {"body": {"mid": "mid.from.send"}}}

    def _pin(chat_id, mid, *, notify=False):
        pin_calls.append((chat_id, mid, notify))
        return {"success": True}

    with (
        patch.object(max_bot, "ensure_max_ready_for_send"),
        patch.object(max_bot, "_throttled_send", side_effect=_send),
        patch.object(max_bot.max_api, "pin_message", side_effect=_pin),
        patch.object(max_bot, "resolve_official_channel_chat_id", return_value=-9001),
    ):
        max_bot.send_to_official_channel("hello pin", pin=True)
    assert send_calls and send_calls[0]["chat_id"] == -9001
    assert pin_calls == [(-9001, "mid.from.send", False)]

    pin_calls.clear()
    with (
        patch.object(max_bot, "ensure_max_ready_for_send"),
        patch.object(max_bot, "_throttled_send", side_effect=_send),
        patch.object(max_bot.max_api, "pin_message", side_effect=_pin),
        patch.object(max_bot, "resolve_official_channel_chat_id", return_value=-9001),
    ):
        max_bot.send_to_official_channel("no pin", pin=False)
    assert pin_calls == []
