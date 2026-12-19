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


def check_kick_vk_test_alert_payloads() -> None:
    """VK offline test uses the newest record; Kick test uses the live channel."""
    from types import SimpleNamespace
    from unittest.mock import patch

    import stream_platforms as sp
    from handlers.wizard import _render_sub_template
    from multistream import MultistreamChannel

    class _Resp:
        def __init__(self, status: int, payload: dict):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

    class _Session:
        def __init__(self):
            self.calls: list[str] = []

        def post(self, url, data=None, headers=None, timeout=None):
            self.calls.append(url)
            return _Resp(200, {"access_token": "tok", "expires_in": 3600})

        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append(url)
            params = params or {}
            if url.endswith("/v1/channel"):
                return _Resp(
                    200,
                    {
                        "data": {
                            "channel": {"nick": "BUSTER", "url": "buster"},
                            "owner": {"nick": "BUSTER"},
                            "stream": {
                                "status": "offline",
                                "title": "old live title",
                                "category": {"title": "IRL"},
                                "id": "stream-1",
                            },
                        }
                    },
                )
            if url.endswith("/v1/stream_records"):
                assert params.get("channel_url") == "buster"
                return _Resp(
                    200,
                    {
                        "data": {
                            "stream_records": [
                                {
                                    "id": "806c32ef-1694-4887-b566-c98657ea490f",
                                    "title": "Стрим 💙🤍",
                                    "category": {"title": "Говорим и смотрим"},
                                }
                            ]
                        }
                    },
                )
            if url.endswith("/public/v1/channels"):
                return _Resp(
                    200,
                    {
                        "data": [
                            {
                                "slug": "casi-gg",
                                "broadcaster_user_id": 1,
                                "stream_title": "Night drive",
                                "category": {"name": "Music Stations"},
                                "stream": {
                                    "is_live": True,
                                    "key": "must-not-leak",
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/public/v1/users"):
                return _Resp(200, {"data": [{"name": "Casi", "email": "hidden@example.com"}]})
            raise AssertionError(url)

    fake = _Session()
    sp._kick_token = ""
    sp._vk_token = ""
    sp._kick_token_expires = 0.0
    sp._vk_token_expires = 0.0
    with patch.object(sp, "KICK_CLIENT_ID", "kid"), patch.object(
        sp, "KICK_CLIENT_SECRET", "ksec"
    ), patch.object(sp, "VKVIDEO_CLIENT_ID", "vid"), patch.object(
        sp, "VKVIDEO_CLIENT_SECRET", "vsec"
    ), patch.object(sp, "_SESSION", fake):
        vk = MultistreamChannel(
            platform="vkplay",
            url="https://live.vkvideo.ru/buster",
            channel_id="buster",
            label="buster",
        )
        vk_stream = sp.vkplay_stream_payload(vk, allow_past=True)
        kick = MultistreamChannel(
            platform="kick",
            url="https://kick.com/casi-gg",
            channel_id="casi-gg",
            label="casi-gg",
        )
        kick_stream = sp.kick_stream_payload(kick)

    assert vk_stream is not None
    assert vk_stream["user_name"] == "BUSTER", vk_stream
    assert vk_stream["title"] == "Стрим 💙🤍", vk_stream
    assert vk_stream["url"] == (
        "https://live.vkvideo.ru/buster/record/806c32ef-1694-4887-b566-c98657ea490f"
    ), vk_stream
    assert kick_stream is not None
    assert kick_stream["user_name"] == "Casi", kick_stream
    assert kick_stream["title"] == "Night drive", kick_stream
    assert kick_stream["game_name"] == "Music Stations", kick_stream
    assert kick_stream["url"] == "https://kick.com/casi-gg", kick_stream
    assert "must-not-leak" not in str(kick_stream)
    assert "hidden@example.com" not in str(kick_stream)

    sub = SimpleNamespace(
        message_template="{username}: {name} {url}",
        stream_platform="vkplay",
        twitch_user_id="ext:vkplay:buster",
        stream_url="https://live.vkvideo.ru/buster",
        multistream_channels="",
        owner_id=1,
        strip_name_mentions=False,
        faceit_player_id="",
    )
    text = _render_sub_template(
        sub,
        vk_stream["user_name"],
        vk_stream["game_name"],
        vk_stream["title"],
        stream=vk_stream,
        lang="ru",
    )
    assert "BUSTER" in text and "Стрим 💙🤍" in text, text
    assert "/record/806c32ef-1694-4887-b566-c98657ea490f" in text, text
