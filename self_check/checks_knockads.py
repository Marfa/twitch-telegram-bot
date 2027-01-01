"""KnockAds — free-only, daily cap, payload allowlist, secret isolation."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch


def check_knockads_request_body_allowlist() -> None:
    import knockads

    body = knockads.build_ad_request_body(
        tg_user_id=42,
        chat_type="private",
        lang="ru",
        block_id="kb_test",
    )
    assert set(body) <= knockads._REQUEST_BODY_KEYS
    assert body == {
        "block_id": "kb_test",
        "tg_user_id": 42,
        "chat_type": "private",
        "lang": "ru",
    }
    blob = repr(body).lower()
    assert "token" not in blob
    assert "secret" not in blob


def check_knockads_auth_headers_only_knockads_key() -> None:
    import knockads

    with patch.object(knockads, "KNOCKADS_API_KEY", "kbk_test_key_only"):
        headers = knockads._auth_headers()
    assert headers["Authorization"] == "Bearer kbk_test_key_only"
    auth = headers["Authorization"].lower()
    assert "telegram_bot_token" not in auth


def check_knockads_sanitizes_send_params_and_urls() -> None:
    import knockads

    clean = knockads._sanitize_send_params(
        {
            "parse_mode": "HTML",
            "protect_content": True,
            "chat_id": 1,
            "reply_markup": {"evil": True},
            "token": "leak",
            "text": "nope",
        }
    )
    assert clean == {"parse_mode": "HTML", "protect_content": True}
    assert knockads._safe_https_url("https://app.knockads.com/c/x") is not None
    assert knockads._safe_https_url("http://insecure.example/") is None


def check_knockads_fetch_posts_allowlisted_json_only() -> None:
    import knockads

    captured: dict = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"no_fill": True, "reason": "cooldown"}

    def _post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        return _Resp()

    with (
        patch.object(knockads, "KNOCKADS_API_KEY", "kbk_x"),
        patch.object(knockads, "KNOCKADS_BLOCK_ID", "kb_block"),
        patch.object(knockads, "KNOCKADS_ENABLED", True),
        patch.object(knockads._SESSION, "post", side_effect=_post),
    ):
        out = knockads.fetch_ad(tg_user_id=7, lang="en")
    assert out == {}
    assert captured["url"] == knockads.AD_ENDPOINT
    assert set(captured["json"]) <= knockads._REQUEST_BODY_KEYS
    assert "TELEGRAM_BOT_TOKEN" not in repr(captured)


def check_knockads_resolve_ad_lang_matches_user() -> None:
    import knockads

    db = MagicMock()
    db.get_user_locale.return_value = "ru"
    assert knockads.resolve_ad_lang(db, 1) == "ru"
    db.get_user_locale.return_value = "uk"
    assert knockads.resolve_ad_lang(db, 1, language_code="en") == "uk"
    db.get_user_locale.return_value = None
    assert knockads.resolve_ad_lang(db, 1, language_code="it-IT") == "it"
    db.get_user_locale.return_value = None
    assert knockads.resolve_ad_lang(db, 1, language_code="es-ES") == "es"
    db.get_user_locale.return_value = ""
    assert knockads.resolve_ad_lang(db, 1, language_code="de") == "en"
    db.get_user_locale.return_value = "RU"
    assert knockads.resolve_ad_lang(db, 1) == "ru"


def check_knockads_skips_premium_and_already_sent() -> None:
    import knockads

    db = MagicMock()
    db.is_bot_blocked.return_value = False
    db.get_knockads_last_ad_at.return_value = 0

    with patch("premium.is_premium", return_value=True):
        assert knockads._eligible_free_user(db, 1) is False

    with patch("premium.is_premium", return_value=False):
        assert knockads._eligible_free_user(db, 1) is True
        db.get_knockads_last_ad_at.return_value = int(time.time())
        assert knockads._eligible_free_user(db, 1) is False


def check_knockads_privacy_copy() -> None:
    from i18n import t as i18n_t

    en = i18n_t("privacy_page_body", "en")
    ru = i18n_t("privacy_page_body", "ru")
    assert "KnockAds" in en and "KnockAds" in ru
    assert "Developer Services Agreement" in en or "Twitch" in en
    assert "Twitch" in ru


def check_knockads_maybe_send_marks_db() -> None:
    import asyncio
    import knockads

    db = MagicMock()
    db.is_bot_blocked.return_value = False
    db.get_knockads_last_ad_at.return_value = 0
    db.get_user_locale.return_value = "en"
    db.ensure_knockads_creative.return_value = {
        "id": 1,
        "status": "approved",
        "notified_at": 1,
        "created": False,
    }
    bot = MagicMock()
    bot.send_message = AsyncMock()

    ad = {
        "text_html": "<b>Hi</b>",
        "button_text": "Open",
        "click_url": "https://app.knockads.com/c/x",
        "send_params": {"parse_mode": "HTML"},
    }

    with (
        patch.object(knockads, "KNOCKADS_API_KEY", "kbk_x"),
        patch.object(knockads, "KNOCKADS_BLOCK_ID", "kb_b"),
        patch.object(knockads, "KNOCKADS_ENABLED", True),
        patch("premium.is_premium", return_value=False),
        patch.object(knockads, "fetch_ad", return_value=ad),
    ):
        ok = asyncio.run(knockads.maybe_send_ad(bot, db, 99, reason="test"))
    assert ok is True
    bot.send_message.assert_awaited()
    db.mark_knockads_ad_sent.assert_called_once_with(99)


def check_knockads_pending_creative_asks_admin_only() -> None:
    import asyncio
    import knockads

    db = MagicMock()
    db.is_bot_blocked.return_value = False
    db.get_knockads_last_ad_at.return_value = 0
    db.get_user_locale.return_value = "ru"
    db.ensure_knockads_creative.return_value = {
        "id": 7,
        "status": "pending",
        "notified_at": 0,
        "created": True,
    }
    bot = MagicMock()
    bot.send_message = AsyncMock()
    ad = {
        "text_html": "<b>Hi</b>",
        "button_text": "Open",
        "click_url": "https://app.knockads.com/c/x",
        "send_params": {"parse_mode": "HTML"},
    }
    with (
        patch.object(knockads, "KNOCKADS_API_KEY", "kbk_x"),
        patch.object(knockads, "KNOCKADS_BLOCK_ID", "kb_b"),
        patch.object(knockads, "KNOCKADS_ENABLED", True),
        patch("premium.is_premium", return_value=False),
        patch.object(knockads, "fetch_ad", return_value=ad),
        patch("config.ADMIN_USER_IDS", [42]),
    ):
        ok = asyncio.run(knockads.maybe_send_ad(bot, db, 99, reason="test"))
    assert ok is False
    db.mark_knockads_ad_sent.assert_not_called()
    db.mark_knockads_creative_notified.assert_called_once_with(7)
    admin_chats = [c.kwargs.get("chat_id") for c in bot.send_message.await_args_list]
    assert 42 in admin_chats
    assert 99 not in admin_chats


def check_knockads_sqlite_creative_roundtrip() -> None:
    import tempfile
    from pathlib import Path

    from db.sqlite import SqliteDatabase

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "knockads.db")
        first = db.ensure_knockads_creative("h:abc", '{"text_html":"Hi"}')
        again = db.ensure_knockads_creative("h:abc", '{"text_html":"Hi"}')
        assert first["created"] is True
        assert again["created"] is False
        assert first["id"] == again["id"]
        assert first["status"] == "pending"
        db.mark_knockads_creative_notified(int(first["id"]))
        stored = db.get_knockads_creative(int(first["id"]))
        assert stored is not None and stored["notified_at"] > 0
        assert db.decide_knockads_creative(int(first["id"]), "approved", 42) == "approved"
        assert db.decide_knockads_creative(int(first["id"]), "rejected", 42) == "approved"


def check_knockads_same_copy_is_one_creative() -> None:
    import knockads

    a = {
        "text_html": "Sale",
        "button_text": "Open",
        "click_url": "https://app.knockads.com/c/aaa?utm_source=x",
        "image_url": "https://cdn.example/a.jpg",
    }
    b = dict(a)
    # Tracking query params do not change the creative identity…
    b["click_url"] = "https://app.knockads.com/c/aaa?utm_source=y&ref=1"
    assert knockads.creative_fingerprint(a) == knockads.creative_fingerprint(b)
    # …but a different click destination does: it needs a fresh admin approval.
    b["click_url"] = "https://app.knockads.com/c/bbb"
    assert knockads.creative_fingerprint(a) != knockads.creative_fingerprint(b)
    b["click_url"] = "https://app.knockads.com/c/aaa"
    b["text_html"] = "Other"
    assert knockads.creative_fingerprint(a) != knockads.creative_fingerprint(b)


def run() -> None:
    check_knockads_request_body_allowlist()
    check_knockads_auth_headers_only_knockads_key()
    check_knockads_sanitizes_send_params_and_urls()
    check_knockads_fetch_posts_allowlisted_json_only()
    check_knockads_resolve_ad_lang_matches_user()
    check_knockads_skips_premium_and_already_sent()
    check_knockads_privacy_copy()
    check_knockads_maybe_send_marks_db()
    check_knockads_pending_creative_asks_admin_only()
    check_knockads_sqlite_creative_roundtrip()
    check_knockads_same_copy_is_one_creative()
