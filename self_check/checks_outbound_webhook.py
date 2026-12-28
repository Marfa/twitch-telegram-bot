"""Universal outbound webhook destination + Max subscriptions API client."""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import max_api
import outbound_webhook as owh
from db.sqlite import SqliteDatabase


def check_outbound_webhook_validate_sign_ssrf() -> None:
    good = "https://hooks.example.com/alerts?x=1"
    assert owh.normalize_webhook_url(good) == good
    assert owh.normalize_webhook_url("http://hooks.example.com/x") is None
    assert owh.normalize_webhook_url("https://127.0.0.1/x") is None
    assert owh.normalize_webhook_url("https://192.168.1.1/x") is None
    assert owh.normalize_webhook_url("https://localhost/x") is None
    assert owh.normalize_webhook_url("") is None

    masked = owh.mask_webhook_url(good)
    assert urlparse(masked).hostname == "hooks.example.com"
    assert "***" in masked
    assert urlparse(masked).path != "/alerts"

    secret = owh.generate_secret()
    assert owh.normalize_secret(secret) == secret
    body = b'{"delivery_id":"d1"}'
    sig = owh.sign_body(body, secret)
    assert sig.startswith("sha256=")
    assert owh.verify_signature(body, secret, sig)
    assert not owh.verify_signature(body, secret, "sha256=deadbeef")

    payload = owh.build_payload(
        delivery_id="d1",
        subscription_id=7,
        owner_id=42,
        alert_type="live",
        twitch_login="MarfaPR",
        text="<b>hi</b>",
        text_format="html",
        photo_url="https://cdn.example/cover.jpg",
        buttons=[("Open", "https://twitch.tv/marfapr"), ("Bad", "javascript:x")],
    )
    assert payload["schema_version"] == owh.SCHEMA_VERSION
    assert payload["twitch_login"] == "marfapr"
    assert payload["photo_url"].startswith("https://")
    assert len(payload["buttons"]) == 1


def check_outbound_webhook_post_mock() -> None:
    url = "https://hooks.example.com/alerts"
    secret = owh.generate_secret()
    session = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    session.post.return_value = resp
    payload = owh.build_payload(
        delivery_id="abc",
        subscription_id=1,
        owner_id=2,
        alert_type="test",
        twitch_login="x",
        text="ping",
    )
    with patch.object(owh, "_resolve_addresses", return_value=["93.184.216.34"]):
        owh.post_webhook(url, secret=secret, payload=payload, session=session)
    assert session.post.called
    args, kwargs = session.post.call_args
    assert args[0] == "https://93.184.216.34/alerts"
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["Host"] == "hooks.example.com"
    headers = kwargs["headers"]
    assert headers[owh.SIGNATURE_HEADER].startswith("sha256=")
    assert headers[owh.DELIVERY_ID_HEADER] == "abc"
    body = kwargs["data"]
    assert owh.verify_signature(body, secret, headers[owh.SIGNATURE_HEADER])


def check_outbound_webhook_ssrf_send_path() -> None:
    """Delivery dials the address checked at send time and follows no redirect."""
    payload = owh.build_payload(
        delivery_id="ssrf",
        subscription_id=1,
        owner_id=2,
        alert_type="test",
        twitch_login="x",
        text="ping",
    )
    secret = owh.generate_secret()
    url = "https://hooks.example.com/alerts"

    # A host whose answer changed to loopback before the send must not be dialled.
    session = MagicMock()
    with patch.object(owh, "_resolve_addresses", return_value=["127.0.0.1"]):
        try:
            owh.post_webhook(url, secret=secret, payload=payload, session=session)
        except owh.OutboundWebhookError as exc:
            assert "invalid webhook url" in str(exc)
        else:
            raise AssertionError("loopback answer must not be sent to")
    assert not session.post.called

    # One blocked answer among the resolved addresses rejects the whole host.
    mixed = ["93.184.216.34", "169.254.169.254"]
    with patch.object(owh, "_resolve_addresses", return_value=mixed):
        try:
            owh.post_webhook(url, secret=secret, payload=payload, session=MagicMock())
        except owh.OutboundWebhookError as exc:
            assert "invalid webhook url" in str(exc)
        else:
            raise AssertionError("metadata address must be rejected")

    # No answer at all: a delivery error, never a connection nobody checked.
    with patch.object(owh, "_resolve_addresses", return_value=[]):
        try:
            owh.post_webhook(url, secret=secret, payload=payload, session=MagicMock())
        except owh.OutboundWebhookError as exc:
            assert "does not resolve" in str(exc)
        else:
            raise AssertionError("unresolvable host must fail delivery")

    # A 3xx answer is a delivery failure, not a followed hop to an unchecked URL.
    session = MagicMock()
    session.post.return_value = MagicMock(status_code=302)
    with patch.object(owh, "_resolve_addresses", return_value=["93.184.216.34"]):
        try:
            owh.post_webhook(url, secret=secret, payload=payload, session=session)
        except owh.OutboundWebhookError as exc:
            assert exc.status_code == 302
        else:
            raise AssertionError("a 302 answer must be a delivery failure")
    assert session.post.call_args.kwargs["allow_redirects"] is False

    # The connection carries the real host for the Host header and for TLS.
    session = MagicMock()
    session.post.return_value = MagicMock(status_code=204)
    with patch.object(owh, "_resolve_addresses", return_value=["93.184.216.34"]):
        owh.post_webhook(url + "?x=1", secret=secret, payload=payload, session=session)
    args, kwargs = session.post.call_args
    assert args[0] == "https://93.184.216.34/alerts?x=1"
    assert kwargs["headers"]["Host"] == "hooks.example.com"
    assert isinstance(session.mount.call_args.args[1], owh._PinnedHostAdapter)

def check_outbound_webhook_subscription_roundtrip() -> None:
    import os
    import tempfile
    from pathlib import Path

    from token_crypto import try_decrypt_secret

    url = "https://hooks.example.com/twitch"
    secret = owh.generate_secret()
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:selfcheck-webhook")
        db = SqliteDatabase(Path(tmp) / "bot.db")
        sid = db.add_subscription(
            owner_id=42,
            twitch_username="marfapr",
            twitch_user_id="123",
            message_template="{username} live",
            dest_type="webhook",
            chat_id=99,
            thread_id=7,
            webhook_url=url,
            webhook_secret=secret,
            pin_message=True,
            delete_previous=True,
        )
        sub = db.get_subscription_by_id(sid)
        assert sub is not None
        assert sub.dest_type == "webhook"
        assert sub.chat_id == 0
        assert sub.thread_id is None
        assert sub.pin_message is False
        assert sub.delete_previous is False
        assert sub.webhook_url.startswith("enc:v2:")
        assert sub.webhook_secret.startswith("enc:v2:")
        assert url not in sub.webhook_url
        assert secret not in sub.webhook_secret
        assert try_decrypt_secret(sub.webhook_url) == url
        assert try_decrypt_secret(sub.webhook_secret) == secret

        ok = db.update_subscription(
            sid,
            42,
            dest_type="dm",
            chat_id=42,
            thread_id=None,
            webhook_url="",
            webhook_secret="",
        )
        assert ok
        sub2 = db.get_subscription_by_id(sid)
        assert sub2 is not None
        assert sub2.dest_type == "dm"
        assert sub2.webhook_url == ""
        assert sub2.webhook_secret == ""


def check_outbound_webhook_docs_and_example_aligned() -> None:
    """Phase 2: sample receiver + docs stay on the same header/contract names."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    docs = (root / "docs" / "outbound-webhook.md").read_text(encoding="utf-8")
    example = (root / "examples" / "outbound_webhook_receiver.py").read_text(
        encoding="utf-8"
    )
    for token in (
        owh.SIGNATURE_HEADER,
        owh.DELIVERY_ID_HEADER,
        "schema_version",
        "delivery_id",
        "sha256=",
    ):
        assert token in docs, token
        assert token in example, token
    assert "hmac.compare_digest" in example
    assert str(owh.SCHEMA_VERSION) in docs

    from health import _markdown_doc_to_html, _webhook_docs_page

    rendered = _markdown_doc_to_html(docs)
    assert "<h1>" in rendered and "Outbound webhook" in rendered
    assert "<table>" in rendered and "<pre><code>" in rendered
    assert "<strong>Webhook</strong>" in rendered
    page = (_webhook_docs_page("en") or b"").decode("utf-8")
    assert "Outbound webhook" in page and "<table>" in page
    assert 'class="sw"' in page and "sw-doc" in page
    assert "/site/css/stillwater.css" in page
    assert "white-space:pre-wrap" not in page
    assert (
        "github.com/Marfa/twitch-telegram-bot/blob/main/outbound_webhook.py"
        in page
    )


def check_max_api_subscribe_mock() -> None:
    import os

    proxy = "socks5h://user:pass@proxy.example:1080"
    with patch.dict(os.environ, {"MAX_PROXY_URL": proxy}):
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"success": True}
        session.request.return_value = resp
        out = max_api.subscribe(
            "https://bot.example.com/hooks/max",
            update_types=["message_created", "bot_started"],
            secret="abcDE-12",
            token="test-token",
            session=session,
        )
        assert out.get("success") is True
        assert session.request.called
        # All MAX traffic goes via _request: dedicated proxy, no redirects.
        assert session.request.call_args.args[0] == "POST"
        called_url = session.request.call_args.args[1]
        assert called_url.endswith("/subscriptions")
        assert session.request.call_args.kwargs["proxies"] == {
            "http": proxy,
            "https": proxy,
        }
        assert session.request.call_args.kwargs["allow_redirects"] is False
        headers = session.request.call_args.kwargs["headers"]
        assert headers["Authorization"] == "test-token"
        body = session.request.call_args.kwargs["json"]
        assert body["url"].startswith("https://")
        assert body["secret"] == "abcDE-12"

        bad = MagicMock()
        bad_resp = MagicMock()
        bad_resp.status_code = 200
        bad_resp.json.return_value = {
            "success": False,
            "code": "proto.payload",
            "message": "bad",
        }
        bad.request.return_value = bad_resp
        try:
            max_api.subscribe(
                "https://bot.example.com/hooks/max",
                token="t",
                session=bad,
            )
            assert False, "expected MaxApiError"
        except max_api.MaxApiError as exc:
            assert exc.code == "proto.payload"


def check_web_site_locale_helpers() -> None:
    import web_site
    from lib.strip_ai_marks import strip_marks

    assert strip_marks("a\u200bb") == "ab"
    assert strip_marks("Оповещения") == "Оповещения"
    dirty = web_site.wrap_doc_page(
        lang="ru",
        title="t",
        hero="h",
        lead="l",
        content_html="<p>x\u200by</p>",
        nav_current="blog",
        path="/blog",
    )
    assert b"\xe2\x80\x8b" not in dirty and b"<p>xy</p>" in dirty

    assert web_site.lang_from_accept("ru-RU,ru;q=0.9,en;q=0.8") == "ru"
    assert web_site.lang_from_accept("it-IT,it;q=0.9") == "it"
    assert web_site.request_lang("uk", "en-US") == "uk"
    assert web_site.request_lang(None, "uk-UA,uk;q=0.8") == "uk"
    assert web_site.landing_page() is not None
    assert web_site.features_page("ru") is not None
    assert web_site.pricing_page("ru") is not None
    assert web_site.blog_page("ru") is not None
    assert web_site.sitemap_bytes() is not None
    assert web_site.robots_bytes() is not None
    assert web_site.llms_txt_bytes() is not None
    assert web_site.safe_file(web_site.SITE_DIR, "../health.py") is None
    assert web_site.safe_file(web_site.SITE_DIR, "css/main.css") is not None
    assert web_site.safe_file(web_site.SITE_DIR, "css/../../health.py") is None
    assert web_site.safe_file(web_site.SITE_DIR, "/etc/passwd") is None
    gallery = web_site.ASSETS_DIR / "gallery" / "ph-gallery-02-alert-types.ru.png"
    assert gallery.is_file()
    assert not (web_site.ASSETS_DIR / "gallery" / "ph-gallery-01-main-menu.ru.png").is_file()
    assert not (web_site.ASSETS_DIR / "gallery" / "ph-gallery-03-templates.ru.png").is_file()
    assert not (web_site.ASSETS_DIR / "gallery" / "ph-gallery-06-import-twitch.ru.png").is_file()
    card = web_site.ASSETS_DIR / "gallery" / "cards" / "card-alerts.ru.png"
    assert card.is_file()
    assert (web_site.ASSETS_DIR / "gallery" / "cards" / "card-settings.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "gallery" / "cards" / "card-chat.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "gallery" / "cards" / "card-drops-catalog.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "gallery" / "cards" / "card-drops-streams.ru.png").is_file()
    landing = web_site.landing_page("ru") or b""
    assert b'url("/site/images/hero-bg.jpg")' in landing
    assert b'rel="preload"' in landing and b"hero-bg.jpg" in landing
    assert b"application/ld+json" in landing
    assert b"fonts.googleapis.com" not in landing
    assert b"GTM-M26XCRLZ" in landing
    assert b"/site/css/stillwater.css" in landing
    assert b"/assets/gallery/cards/card-alerts.ru.png" in landing
    assert b"/assets/gallery/cards/card-drops-catalog.ru.png" in landing
    assert b"/assets/gallery/cards/card-drops-streams.ru.png" in landing
    assert b"/assets/gallery/cards/card-settings.ru.png" in landing
    assert b"/assets/gallery/cards/card-chat.ru.png" in landing
    assert b"/assets/gallery/ph-gallery-02-alert-types.ru.png" in landing
    assert b"hero-visual" in landing
    assert b'class="lang-switch"' in landing
    assert b'rel="canonical" href="https://twitchbot.games/"' in landing
    assert b'href="/features?lang=ru"' in landing
    assert b'href="/pricing?lang=ru"' in landing
    assert b'href="/blog?lang=ru"' in landing
    assert b"sw-footer" in landing
    assert b"grid-template-columns: repeat(3, minmax(0, 1fr))" in landing
    assert "Настройки".encode() in landing and "История".encode() in landing
    assert "Расписание".encode() in landing and "Чат".encode() in landing
    assert b'id="twitch-live"' in landing
    assert b"/site/js/twitch-live.js" in landing
    landing_en = web_site.landing_page("en") or b""
    assert b'rel="canonical" href="https://twitchbot.games/?lang=en"' in landing_en
    assert b"<html lang=\"en\">" in landing_en
    assert b"Never miss a stream you care about." in landing_en
    assert b'href="/features?lang=en"' in landing_en
    assert b'href="/blog?lang=ru"' not in landing_en
    assert b'class="lang-switch"' in landing_en
    assert b'data-lang="en" class="is-active"' in landing_en
    landing_uk = web_site.landing_page("uk") or b""
    assert b'rel="canonical" href="https://twitchbot.games/?lang=uk"' in landing_uk
    assert "Не пропустіть стрім".encode() in landing_uk
    assert b'hreflang="ru" href="https://twitchbot.games/"' in landing_en
    features = web_site.features_page("ru")
    features_en = web_site.features_page("en")
    pricing = web_site.pricing_page("ru")
    blog = web_site.blog_page("ru")
    assert "Возможности".encode() in features and b"sw-footer" in features
    assert b"application/ld+json" in features
    assert b"fonts.googleapis.com" not in features
    assert b'rel="canonical" href="https://twitchbot.games/features?lang=ru"' in features
    # EN canonical is bare path (aligns with sitemap <loc> / x-default).
    assert b'rel="canonical" href="https://twitchbot.games/features"' in features_en
    assert b'rel="canonical" href="https://twitchbot.games/features?lang=en"' not in features_en
    assert b"/assets/gallery/cards/card-alerts.ru.png" in features
    assert b"/assets/gallery/cards/card-chat.ru.png" in features
    assert b"/assets/gallery/cards/card-drops-catalog.ru.png" in features
    assert b"/assets/gallery/cards/card-drops-streams.ru.png" in features
    assert "Twitch Drops".encode() in features
    assert b"sw-feature-gallery" in features
    assert "В боте".encode() not in features
    assert b"__SHOT:" not in features
    assert b'id="twitch-live"' in features
    assert b"/site/js/twitch-live.js" in features
    assert "Тарифы".encode() in pricing and b"20 Stars" in pricing
    assert "Реклама канала".encode() in pricing
    assert b"300 Stars" in pricing
    assert b'id="twitch-live-inline"' in pricing
    assert b'id="twitch-live"' in pricing
    assert "Статьи".encode() in blog and b"/blog" in blog
    assert b'href="/blog?lang=ru"' in blog
    assert b'rel="canonical" href="https://twitchbot.games/blog?lang=ru"' in blog
    assert b'hreflang="en"' not in blog
    assert b'id="twitch-live"' in blog
    assert b"/blog/kak-sozdavat-ai-klipy-iz-vod-twitch?lang=ru" in blog
    assert b"/blog/kak-otsledivat-follow-unfollow-twitch?lang=ru" in blog
    assert b"/blog/kak-otsledivat-skidki-na-igry?lang=ru" in blog
    assert b"/blog/kak-uznat-o-twitch-drops-cherez-bota?lang=ru" in blog
    assert b"/blog/kak-upravlyat-raspisaniem-twitch-cherez-bota?lang=ru" in blog
    assert b"/blog/kak-zritelyu-poluchat-opovesheniya-o-strimah?lang=ru" in blog
    assert b"/blog/kak-opoveshat-zritelej-o-predstoyashchih-strimah?lang=ru" in blog
    assert b"sw-post-card" in blog
    assert b"sw-post-grid" in blog
    ai_clips = web_site.blog_post_page("kak-sozdavat-ai-klipy-iz-vod-twitch")
    assert ai_clips is not None
    assert b"BlogPosting" in ai_clips
    assert b"/assets/blog/ai-clips-hub.ru.png" in ai_clips
    assert (web_site.ASSETS_DIR / "blog" / "ai-clips-hub.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "gallery" / "cards" / "card-ai-clips.ru.png").is_file()
    follow_mon = web_site.blog_post_page("kak-otsledivat-follow-unfollow-twitch")
    assert follow_mon is not None
    assert b"BlogPosting" in follow_mon
    assert b"/assets/blog/follow-monitor-hub.ru.png" in follow_mon
    assert b"/assets/blog/follow-monitor-twitch-gap.ru.png" in follow_mon
    assert b"/assets/blog/follow-monitor-digest.ru.png" in follow_mon
    assert (web_site.ASSETS_DIR / "blog" / "follow-monitor-hub.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "follow-monitor-twitch-gap.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "follow-monitor-digest.ru.png").is_file()
    giveaways = web_site.blog_post_page("kak-otsledivat-skidki-na-igry")
    assert giveaways is not None
    assert b"BlogPosting" in giveaways
    assert b"/assets/blog/giveaways-hub.ru.png" in giveaways
    assert b"/assets/blog/giveaways-card.ru.png" in giveaways
    assert b'href="https://isthereanydeal.com"' in giveaways
    assert (web_site.ASSETS_DIR / "blog" / "giveaways-hub.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "giveaways-card.ru.png").is_file()
    drops = web_site.blog_post_page("kak-uznat-o-twitch-drops-cherez-bota")
    assert drops is not None
    assert b"BlogPosting" in drops
    assert b"/assets/gallery/cards/card-drops-catalog.ru.png" in drops
    assert b"/assets/gallery/cards/card-drops-streams.ru.png" in drops
    assert b"twitchdrops.app" in drops
    schedule = web_site.blog_post_page(
        "kak-upravlyat-raspisaniem-twitch-cherez-bota"
    )
    assert schedule is not None
    assert b"BlogPosting" in schedule
    assert b"/assets/gallery/cards/card-schedule.ru.png" in schedule
    assert b"/assets/blog/schedule-slots-day.ru.png" in schedule
    assert (web_site.ASSETS_DIR / "blog" / "schedule-slots-day.ru.png").is_file()
    assert b'id="lightbox"' in schedule
    post = web_site.blog_post_page(
        "kak-opoveshat-zritelej-o-predstoyashchih-strimah"
    )
    assert post is not None
    assert b"BlogPosting" in post
    assert b"/assets/blog/upcoming-remind.ru.png" in post
    assert b"/assets/blog/live-go.ru.png" in post
    assert b"/assets/blog/live-extras.ru.png" in post
    assert b"/assets/blog/when-stream-group.ru.png" in post
    assert b'id="lightbox"' in post
    assert b"sw-doc figure img" in post
    viewer = web_site.blog_post_page("kak-zritelyu-poluchat-opovesheniya-o-strimah")
    assert viewer is not None
    assert b"BlogPosting" in viewer
    assert b"/assets/blog/viewer-category-change.ru.png" in viewer
    assert b"/assets/blog/viewer-ignore-keywords.ru.png" in viewer
    assert b"/assets/blog/viewer-category-filter.ru.png" in viewer
    assert b"IGDB.com" in viewer
    assert (web_site.ASSETS_DIR / "blog" / "upcoming-remind.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "live-go.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "live-extras.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "when-stream-group.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "viewer-category-change.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "viewer-ignore-keywords.ru.png").is_file()
    assert (web_site.ASSETS_DIR / "blog" / "viewer-category-filter.ru.png").is_file()
    features_en_nav = web_site.features_page("en")
    assert b'href="/blog?lang=ru"' not in features_en_nav
    sitemap = web_site.sitemap_bytes() or b""
    assert b"/features" in sitemap and b"/pricing" in sitemap
    assert b'hreflang="ru" href="https://twitchbot.games/"' in sitemap
    assert b"https://twitchbot.games/blog/</loc>" in sitemap
    assert b"https://twitchbot.games/blog?lang=ru" not in sitemap
    assert (
        b"https://twitchbot.games/blog/kak-sozdavat-ai-klipy-iz-vod-twitch/</loc>"
        in sitemap
    )
    assert (
        b"https://twitchbot.games/blog/kak-otsledivat-follow-unfollow-twitch/</loc>"
        in sitemap
    )
    assert (
        b"https://twitchbot.games/blog/kak-otsledivat-skidki-na-igry/</loc>"
        in sitemap
    )
    assert (
        b"https://twitchbot.games/blog/kak-uznat-o-twitch-drops-cherez-bota/</loc>"
        in sitemap
    )
    assert (
        b"https://twitchbot.games/blog/kak-upravlyat-raspisaniem-twitch-cherez-bota/</loc>"
        in sitemap
    )
    assert (
        b"https://twitchbot.games/blog/kak-zritelyu-poluchat-opovesheniya-o-strimah/</loc>"
        in sitemap
    )
    assert (
        b"https://twitchbot.games/blog/kak-opoveshat-zritelej-o-predstoyashchih-strimah/</loc>"
        in sitemap
    )
    assert b"/classic" not in sitemap
    assert b'hreflang="x-default" href="https://twitchbot.games/webhook"' in sitemap
    assert b'hreflang="x-default" href="https://twitchbot.games/privacy"' in sitemap
    assert b'hreflang="x-default" href="https://twitchbot.games/placeholders"' in sitemap
    assert b'hreflang="x-default" href="https://twitchbot.games/guide"' in sitemap
    assert web_site._page_canonical("/webhook", "en") == "https://twitchbot.games/webhook"
    assert (
        web_site._page_canonical("/webhook", "ru")
        == "https://twitchbot.games/webhook?lang=ru"
    )
    hero = web_site.SITE_DIR / "images" / "hero-bg.jpg"
    if hero.is_file():
        assert b'url("/site/images/hero-bg.jpg")' in landing
    logo = web_site.SITE_DIR / "images" / "logo-square.png"
    if logo.is_file():
        logo_v = str(int(logo.stat().st_mtime))
        assert f"logo-square.png?v={logo_v}".encode() in landing
    guide = web_site.guide_page("ru") or b""
    assert b"/site/css/stillwater.css" in guide
    assert b"sw-doc" in guide
    css_raw = web_site.read_site_file("css/site.css")
    assert css_raw is not None
    css_out = web_site.apply_css_asset_versions(css_raw[0], "css/site.css")
    logo = web_site.SITE_DIR / "images" / "logo-square.png"
    if logo.is_file():
        logo_v = str(int(logo.stat().st_mtime))
        assert f"logo-square.png?v={logo_v}".encode() in css_out


def run() -> None:
    check_outbound_webhook_validate_sign_ssrf()
    check_outbound_webhook_post_mock()
    check_outbound_webhook_ssrf_send_path()
    check_outbound_webhook_subscription_roundtrip()
    check_outbound_webhook_docs_and_example_aligned()
    check_web_site_locale_helpers()
    check_max_api_subscribe_mock()
