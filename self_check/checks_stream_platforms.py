"""External stream platform URL parse / identity helpers."""

from __future__ import annotations

import tempfile
from pathlib import Path

from stream_platforms import (
    channel_from_subscription,
    external_user_id,
    looks_like_external_stream_url,
    parse_external_stream_url,
    parse_external_user_id,
)


def check_external_stream_parse_urls() -> None:
    gg = parse_external_stream_url("https://goodgame.ru/Abver")
    assert gg is not None and gg.platform == "goodgame"

    vk = parse_external_stream_url("https://live.vkvideo.ru/play_code")
    assert vk is not None and vk.platform == "vkplay"

    yt = parse_external_stream_url(
        "https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw"
    )
    assert yt is not None and yt.platform == "youtube"

    tt = parse_external_stream_url("https://www.tiktok.com/@someone/live")
    assert tt is not None and tt.platform == "tiktok" and tt.channel_id == "someone"

    kick = parse_external_stream_url("https://kick.com/xqc")
    assert kick is not None
    assert kick.platform == "kick"
    assert kick.channel_id == "xqc"
    assert kick.url == "https://kick.com/xqc"

    # Trovo is shut down — URLs must not parse as an external platform.
    assert parse_external_stream_url("https://trovo.live/SomeStreamer") is None
    assert parse_external_stream_url("https://trovo.live/s/SomeStreamer/123") is None
    assert not looks_like_external_stream_url("trovo.live/foo")

    assert parse_external_stream_url("https://example.com/nope") is None
    assert parse_external_stream_url("just-a-username") is None

    assert looks_like_external_stream_url("https://kick.com/xqc")
    assert not looks_like_external_stream_url("https://twitch.tv/marfapr")
    assert not looks_like_external_stream_url("marfapr")


def check_external_user_id_roundtrip() -> None:
    uid = external_user_id("kick", "xqc")
    assert uid == "ext:kick:xqc"
    parsed = parse_external_user_id(uid)
    assert parsed == ("kick", "xqc")
    assert parse_external_user_id("12345") is None
    assert parse_external_user_id("ext:unknown:x") is None
    assert parse_external_user_id("ext:trovo:x") is None

    ch = channel_from_subscription(
        stream_platform="kick",
        twitch_username="xqc",
        twitch_user_id="ext:kick:xqc",
        stream_url="https://kick.com/xqc",
    )
    assert ch is not None
    assert ch.platform == "kick"
    assert ch.channel_id == "xqc"


def check_external_live_stream_id_stable() -> None:
    """External go-live must use a stable stream id (no minute buckets / restarts)."""
    import ast
    import inspect

    from handlers import notifications as notif

    src = inspect.getsource(notif._check_external_live_alerts)
    # Regression: uid:{epoch//60} looked like a Helix restart every minute.
    assert "time.time()" not in src
    assert "// 60" not in src
    assert "stream_id_restart_uids" not in src
    # Stable id while online.
    assert '"id": uid' in src or "'id': uid" in src
    # Probe failures must not flip last_live (unknown set).
    assert "unknown" in src
    # Sanity: function still parses.
    ast.parse(src)


def check_external_probe_failure_logging() -> None:
    """Provider blips warn; only a channel that keeps failing logs one error."""
    import logging

    from handlers import notifications as notif

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    notif.logger.addHandler(handler)
    uid = "ext:kick:selfcheck"
    notif._external_probe_failures.pop(uid, None)
    try:
        for _ in range(notif.EXTERNAL_PROBE_ERROR_AFTER + 5):
            notif._note_external_probe_failure(uid, "kick", RuntimeError("Kick HTTP 500"))
        errors = [r for r in records if r.levelno >= logging.ERROR]
        warnings = [r for r in records if r.levelno == logging.WARNING]
        assert len(errors) == 1 and errors[0].exc_info
        assert len(warnings) == notif.EXTERNAL_PROBE_ERROR_AFTER - 1
        assert all(not r.exc_info for r in warnings)

        records.clear()
        notif._note_external_probe_ok(uid)
        assert uid not in notif._external_probe_failures
        assert [r.levelno for r in records] == [logging.INFO]

        records.clear()
        notif._note_external_probe_failure(uid, "kick", RuntimeError("reset"))
        assert [r.levelno for r in records] == [logging.WARNING]
    finally:
        notif._external_probe_failures.pop(uid, None)
        notif.logger.removeHandler(handler)


def check_external_subscription_db() -> None:
    from db import open_database

    with tempfile.TemporaryDirectory() as tmp:
        db = open_database(Path(tmp) / "ext.db")
        try:
            sub_id = db.add_subscription(
                owner_id=42,
                twitch_username="xqc",
                twitch_user_id="ext:kick:xqc",
                message_template="{username} live {url}",
                dest_type="dm",
                chat_id=42,
                thread_id=None,
                notify_on_live=True,
                stream_platform="kick",
                stream_url="https://kick.com/xqc",
            )
            sub = db.get_subscription_by_id(sub_id)
            assert sub is not None
            assert sub.stream_platform == "kick"
            assert sub.stream_url == "https://kick.com/xqc"
            assert "ext:kick:xqc" not in db.get_unique_twitch_user_ids()
            ext = db.get_enabled_external_live_subscriptions()
            assert any(s.id == sub_id for s in ext)
            # Sync-unfollow must ignore non-Twitch platforms (prod Postgres
            # previously missed this and prompted for GG/VK/Kick/YouTube/TikTok).
            asked = db.get_unfollowed_manual_alert_streamers(
                42, keep_twitch_user_ids=set()
            )
            assert asked == []
            # Dual-backend parity: Postgres query must exclude ext:/non-twitch.
            from pathlib import Path as _P

            pg_src = _P("db/postgres.py").read_text(encoding="utf-8")
            assert "twitch_user_id NOT LIKE 'ext:%%'" in pg_src
            assert "COALESCE(stream_platform, 'twitch') = 'twitch'" in pg_src
        finally:
            close = getattr(db, "close", None)
            if callable(close):
                close()
