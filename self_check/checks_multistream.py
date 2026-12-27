"""Multistream URL parse / dump helpers."""

from __future__ import annotations

import json
import time

from multistream import (
    MultistreamChannel,
    dump_multistream_channels,
    error_line_looks_like_youtube,
    parse_multistream_channels,
    parse_multistream_url,
)


def check_multistream_parse_urls() -> None:
    gg = parse_multistream_url("https://goodgame.ru/Abver")
    assert gg is not None
    assert gg.platform == "goodgame"
    assert gg.channel_id == "Abver"

    vk = parse_multistream_url("https://live.vkvideo.ru/play_code")
    assert vk is not None
    assert vk.platform == "vkplay"
    assert vk.channel_id == "play_code"

    yt = parse_multistream_url("https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw")
    assert yt is not None
    assert yt.platform == "youtube"
    assert yt.channel_id.startswith("UC")

    tt = parse_multistream_url("https://www.tiktok.com/@someone/live")
    assert tt is not None
    assert tt.platform == "tiktok"
    assert tt.channel_id == "someone"
    assert tt.url.endswith("/@someone/live")
    assert parse_multistream_url("https://www.tiktok.com/@streamer").platform == "tiktok"

    assert parse_multistream_url("https://example.com/nope") is None

    from unittest.mock import patch

    demo_cid = "UCXuqSBlHAE6Xw-yeJA0Tunw"
    with patch(
        "multistream._youtube_resolve_video",
        return_value=(demo_cid, "Demo Channel"),
    ) as resolve_video:
        live = parse_multistream_url(
            "https://www.youtube.com/live/exJzZNFnmYs?pp=0AUB"
        )
        assert live is not None
        assert live.platform == "youtube"
        assert live.channel_id == demo_cid
        assert live.label == "Demo Channel"
        assert live.url == f"https://www.youtube.com/channel/{demo_cid}"
        resolve_video.assert_called_with("exJzZNFnmYs")

        watch = parse_multistream_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert watch is not None and watch.channel_id == demo_cid
        short = parse_multistream_url("https://youtu.be/dQw4w9WgXcQ")
        assert short is not None and short.channel_id == demo_cid

    with patch("multistream._youtube_resolve_video", return_value=None):
        assert parse_multistream_url("https://youtu.be/dQw4w9WgXcQ") is None
        assert (
            parse_multistream_url("https://www.youtube.com/live/not-a-valid-id")
            is None
        )

    assert error_line_looks_like_youtube("https://www.youtube.com/@someone")
    assert error_line_looks_like_youtube("youtu.be/dQw4w9WgXcQ")
    assert not error_line_looks_like_youtube("https://evil.com/youtube.com/phish")
    assert not error_line_looks_like_youtube("https://goodgame.ru/x")


def check_multistream_dump_roundtrip() -> None:
    raw = dump_multistream_channels(
        [
            MultistreamChannel(
                platform="goodgame",
                url="https://goodgame.ru/Abver",
                channel_id="Abver",
                label="Abver",
            ),
            MultistreamChannel(
                platform="vkplay",
                url="https://live.vkvideo.ru/play_code",
                channel_id="play_code",
                label="play_code",
            ),
        ]
    )
    parsed = parse_multistream_channels(raw)
    assert len(parsed) == 2
    assert parsed[0].platform == "goodgame"
    assert parsed[1].channel_id == "play_code"
    assert parse_multistream_channels("") == []
    assert parse_multistream_channels("[]") == []


def check_multistream_status_placeholders() -> None:
    from multistream import STATUS_OFFLINE, STATUS_ONLINE, status_placeholders
    from unittest.mock import patch

    raw = dump_multistream_channels(
        [
            MultistreamChannel(
                platform="goodgame",
                url="https://goodgame.ru/Abver",
                channel_id="Abver",
                label="Abver",
            ),
            MultistreamChannel(
                platform="tiktok",
                url="https://www.tiktok.com/@streamer/live",
                channel_id="streamer",
                label="@streamer",
            ),
        ]
    )
    with patch("multistream._live_state", return_value=(True, "https://goodgame.ru/Abver")):
        vals = status_placeholders(raw, "{goodgame_status} {vkplay_status}")
    assert vals["goodgame_status"] == STATUS_ONLINE
    assert vals["vkplay_status"] == "—"
    assert vals["youtube_status"] == "—"
    assert vals["tiktok_status"] == "—"
    with patch("multistream._live_state", return_value=(False, "https://goodgame.ru/Abver")):
        vals = status_placeholders(raw, "{goodgame_status}")
    assert vals["goodgame_status"] == STATUS_OFFLINE
    # URL-only for TikTok: no live probe — canonical /live link
    urls = status_placeholders(raw, "{tiktok_url} {goodgame_url}")
    assert urls["tiktok_url"] == "https://www.tiktok.com/@streamer/live"
    assert urls["goodgame_url"] == "https://goodgame.ru/Abver"
    assert urls["youtube_url"] == "—"
    with patch(
        "multistream._live_state",
        return_value=(True, "https://www.youtube.com/watch?v=abc"),
    ):
        yt_raw = dump_multistream_channels(
            [
                MultistreamChannel(
                    platform="youtube",
                    url="https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxx",
                    channel_id="UCxxxxxxxxxxxxxxxxxxxx",
                    label="UCxxxxxxxxxxxxxxxxxxxx",
                )
            ]
        )
        yt_vals = status_placeholders(
            yt_raw, "{youtube_status} {youtube_url}"
        )
    assert yt_vals["youtube_status"] == STATUS_ONLINE
    assert yt_vals["youtube_url"] == "https://www.youtube.com/watch?v=abc"
    # Template without status tokens → still returns defaults, no live checks needed
    # beyond parse; empty needed list early path when template has no tokens:
    empty = status_placeholders(raw, "hello {username}")
    assert empty["goodgame_status"] == "—"
    assert empty["tiktok_url"] == "—"


def check_multistream_prompt_i18n_format() -> None:
    """Literal {goodgame_status} in prompts must be escaped for str.format."""
    from i18n import SUPPORTED_LOCALES, t
    from multistream import MULTISTREAM_MAX

    for lang in SUPPORTED_LOCALES:
        empty = t("multistream_prompt_empty", lang, max=MULTISTREAM_MAX)
        assert "{goodgame_status}" in empty
        assert "{vkplay_status}" in empty
        assert "{youtube_status}" in empty
        assert "{tiktok_status}" in empty
        assert "{goodgame_url}" in empty
        assert "{tiktok_url}" in empty
        filled = t(
            "multistream_prompt",
            lang,
            max=MULTISTREAM_MAX,
            list="• GoodGame: Abver",
        )
        assert "Abver" in filled
        assert "{goodgame_status}" in filled
        assert "{tiktok_status}" in filled


class _FakeYouTubeResponse:
    """Minimal stand-in for a requests.Response from the YouTube API."""

    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self.text = json.dumps(payload)
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeYouTubeSession:
    def __init__(self, responses: list[tuple[int, dict]]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        status, payload = self.responses.pop(0) if self.responses else (200, {})
        return _FakeYouTubeResponse(status, payload)


def _reset_youtube_probe() -> None:
    import multistream as ms

    ms._youtube_persist_enabled = False
    ms._youtube_state_loaded = True
    ms.youtube_search_budget = ms.YouTubeSearchBudget()
    ms.youtube_data_budget = ms.YouTubeSearchBudget(label="data")
    ms.youtube_live_cache.clear()
    ms._youtube_live_seen.clear()
    ms._youtube_uploads.clear()
    ms._youtube_quota_alerted_until.clear()


def _youtube_live_responses(*, live_id: str | None) -> list[tuple[int, dict]]:
    videos = []
    if live_id:
        videos.append(
            {"id": live_id, "snippet": {"liveBroadcastContent": "live"}}
        )
    return [
        (
            200,
            {
                "items": [
                    {
                        "contentDetails": {
                            "relatedPlaylists": {"uploads": "UU1"}
                        }
                    }
                ]
            },
        ),
        (
            200,
            {"items": [{"contentDetails": {"videoId": live_id or "vid-old"}}]},
        ),
        (200, {"items": videos}),
    ]


def _youtube_search_live(live_id: str | None) -> tuple[int, dict]:
    if not live_id:
        return (200, {"items": []})
    return (200, {"items": [{"id": {"videoId": live_id}}]})


def check_youtube_live_probe_quota() -> None:
    """A 60 s poll must not spend the 100-call daily search quota in 100 minutes."""
    from unittest.mock import patch

    import multistream as ms

    with patch("multistream.YOUTUBE_API_KEY", "test-key"):
        # The cached answer serves every poll tick between two probes, and a
        # one-shot gate can still ask for a new probe.
        _reset_youtube_probe()
        fake = _FakeYouTubeSession(
            _youtube_live_responses(live_id="vid-1")
            + [
                (
                    200,
                    {
                        "items": [
                            {
                                "id": "vid-1",
                                "snippet": {"liveBroadcastContent": "none"},
                            }
                        ]
                    },
                )
            ]
            + _youtube_live_responses(live_id=None)[1:]
        )
        with patch("multistream._SESSION", fake):
            assert ms._youtube_live_video_id("UC1") == "vid-1"
            assert ms._youtube_live_video_id("UC1") == "vid-1"
            assert ms._youtube_live_video_id("UC1") == "vid-1"
            assert len(fake.calls) == 3
            assert ms._youtube_live_video_id("UC1", fresh=True) is None
            assert len(fake.calls) == 6

        # A live that is older than the uploads page is found once via search,
        # then kept by rechecking that video id.
        _reset_youtube_probe()
        fake = _FakeYouTubeSession(
            _youtube_live_responses(live_id=None)
            + [_youtube_search_live("vid-old-live")]
            + [
                (
                    200,
                    {
                        "items": [
                            {
                                "id": "vid-old-live",
                                "snippet": {"liveBroadcastContent": "live"},
                            }
                        ]
                    },
                )
            ]
        )
        with patch("multistream._SESSION", fake), patch(
            "multistream.youtube_live_probe_interval", return_value=0.0
        ):
            assert ms._youtube_live_video_id("UC1") == "vid-old-live"
            assert len(fake.calls) == 4
            assert ms._youtube_live_video_id("UC1") == "vid-old-live"
            assert len(fake.calls) == 5
            assert all("eventType" not in call for call in fake.calls[4:])

        # A known offline channel does not spend search quota on the next poll.
        _reset_youtube_probe()
        fake = _FakeYouTubeSession(
            _youtube_live_responses(live_id=None)
            + [_youtube_search_live(None)]
            + _youtube_live_responses(live_id=None)[1:]
        )
        with patch("multistream._SESSION", fake), patch(
            "multistream.youtube_live_probe_interval", return_value=0.0
        ):
            assert ms._youtube_live_video_id("UC1") is None
            assert len(fake.calls) == 4
            assert ms._youtube_live_video_id("UC1") is None
            assert len(fake.calls) == 6

        # A failed channels lookup is not a missing uploads playlist.
        _reset_youtube_probe()
        fake = _FakeYouTubeSession([(500, {"error": "nope"})])
        with patch("multistream._SESSION", fake):
            failed = False
            try:
                ms._youtube_live_video_id("UC1")
            except RuntimeError:
                failed = True
            assert failed
            assert len(fake.calls) == 1

        # A 429 keeps the last known answer; a channel with no answer reports a
        # deferred probe, so live alerts keep the previous state.
        _reset_youtube_probe()
        fake = _FakeYouTubeSession(
            _youtube_live_responses(live_id=None)
            + [_youtube_search_live(None)]
            + [(429, {"error": {"errors": [{"reason": "quotaExceeded"}]}})]
        )
        with patch("multistream._SESSION", fake), patch(
            "multistream.youtube_live_probe_interval", return_value=0.0
        ):
            assert ms._youtube_live_video_id("UC1") is None
            failed = False
            try:
                ms._youtube_live_video_id("UC1")
            except RuntimeError:
                failed = True
            assert failed, "a 429 must not look like an offline channel"
            assert ms._youtube_live_video_id("UC1") is None
            deferred = False
            try:
                ms._youtube_live_video_id("UC2")
            except RuntimeError:
                deferred = True
            assert deferred, "no cached answer and a spent quota defers the probe"

        # The window refuses calls past the allowance.
        _reset_youtube_probe()
        budget = ms.youtube_search_budget
        budget.spend(2)
        budget.spend(2)
        over = False
        try:
            budget.spend(2)
        except ms.YouTubeSearchQuotaExhausted:
            over = True
        assert over
        assert budget.wait_seconds(2) > 0

        # One probe turn is the day divided between the polled channels, so the
        # allowance covers every channel instead of the first one taking it.
        _reset_youtube_probe()
        now = time.time()
        ms._youtube_live_seen.update({"UC1": now, "UC2": now})
        interval = ms.youtube_live_probe_interval(now)
        per_channel = (
            ms._YOUTUBE_SEARCH_WINDOW_SEC
            * 2
            * ms._YOUTUBE_LIVE_UNITS_PER_PROBE
            / ms.YOUTUBE_DATA_UNITS_PER_DAY
        )
        assert interval >= per_channel - 1
        spent_per_day = (
            2 * ms._YOUTUBE_LIVE_UNITS_PER_PROBE * ms._YOUTUBE_SEARCH_WINDOW_SEC / interval
        )
        assert spent_per_day <= ms.YOUTUBE_DATA_UNITS_PER_DAY

        # A channel only the multistream gate checks is a one-shot probe: it
        # must not stretch the polled channel's interval and hide a short live.
        _reset_youtube_probe()
        now = time.time()
        ms._youtube_live_seen["UC1"] = now
        with patch(
            "multistream._SESSION",
            _FakeYouTubeSession(
                _youtube_live_responses(live_id=None) + [_youtube_search_live(None)]
            ),
        ):
            assert ms._youtube_live_video_id("UC2", fresh=True) is None
        assert "UC2" not in ms._youtube_live_seen
        with patch("multistream._YOUTUBE_LIVE_PROBE_MIN_INTERVAL_SEC", 0.0):
            one_channel = ms.youtube_live_probe_interval(now)
            ms._youtube_live_seen["UC3"] = now
            two_channel = ms.youtube_live_probe_interval(now)
        assert one_channel < two_channel, (
            f"a gate-only channel lengthened the poll interval: {one_channel}"
        )
        assert ms.youtube_live_probe_interval(now) >= ms._YOUTUBE_LIVE_PROBE_MIN_INTERVAL_SEC

        # A 429 waits past the Pacific-midnight quota reset, not a short cap
        # that retries while the provider still answers 429.
        _reset_youtube_probe()
        reset_wait = ms._seconds_until_youtube_quota_reset()
        assert 0 < reset_wait <= ms._YOUTUBE_SEARCH_WINDOW_SEC + 300
        with patch("analytics.capture") as quota_event, patch(
            "analytics.capture_exception"
        ) as quota_exc:
            ms.youtube_search_budget.got_429()
            ms.youtube_search_budget.got_429()
            assert quota_event.call_count == 1
            assert quota_event.call_args.args[1] == "youtube_quota_limit"
            assert quota_event.call_args.args[2]["bucket"] == "search"
            assert quota_event.call_args.args[2]["reason"] == "http_429"
            assert quota_exc.call_count == 1
            assert isinstance(quota_exc.call_args.args[0], ms.YouTubeQuotaLimitHit)
        assert ms.youtube_search_budget.wait_seconds(1) >= reset_wait - 1

        # The local allowance also raises a PostHog alert, once per pause.
        _reset_youtube_probe()
        with patch("analytics.capture") as quota_event, patch(
            "analytics.capture_exception"
        ):
            ms.youtube_data_budget.spend(1)
            blocked = False
            try:
                ms.youtube_data_budget.spend(1)
            except ms.YouTubeSearchQuotaExhausted:
                blocked = True
            assert blocked
            try:
                ms.youtube_data_budget.spend(1)
            except ms.YouTubeSearchQuotaExhausted:
                pass
            assert quota_event.call_count == 1
            assert quota_event.call_args.args[2]["bucket"] == "data"
            assert quota_event.call_args.args[2]["reason"] == "allowance"

        # A restart must keep the spent search allowance and the 429 pause.
        import tempfile
        from pathlib import Path

        _reset_youtube_probe()
        with tempfile.TemporaryDirectory() as tmp:
            ms._youtube_persist_enabled = True
            ms._youtube_state_path_override = Path(tmp) / "youtube_quota_state.json"
            ms.youtube_search_budget.spend(2)
            ms.youtube_search_budget.spend(2)
            ms.youtube_search_budget.got_429()
            saved_pause = ms.youtube_search_budget.wait_seconds(1)
            ms.youtube_search_budget = ms.YouTubeSearchBudget()
            ms._youtube_state_loaded = False
            ms.load_youtube_state()
            assert ms.youtube_search_budget.wait_seconds(1) >= saved_pause - 1
            over = False
            try:
                ms.youtube_search_budget.spend(2)
            except ms.YouTubeSearchQuotaExhausted:
                over = True
            assert over, "restart reset the YouTube search allowance"
        ms._youtube_state_path_override = None
        _reset_youtube_probe()


def check_tiktok_429_backoff() -> None:
    """A TikTok 429 pauses further live checks instead of retrying every poll."""
    from unittest.mock import patch

    import multistream as ms

    class _Resp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    class _Session:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return self.responses.pop(0)

    live = {"data": {"liveRoom": {"status": 2}}}
    ms.reset_tiktok_backoff_for_tests()
    fake = _Session([_Resp(429), _Resp(200, live)])
    with patch("multistream._SESSION", fake):
        raised = False
        try:
            ms._tiktok_online("someone")
        except ms.TikTokRateLimited:
            raised = True
        assert raised
        assert fake.calls == 1
        raised = False
        try:
            ms._tiktok_online("someone")
        except ms.TikTokRateLimited:
            raised = True
        assert raised
        assert fake.calls == 1, "pause must skip the next TikTok request"
        ms._tiktok_pause_until = 0.0
        assert ms._tiktok_online("someone") is True
        assert fake.calls == 2
    ms.reset_tiktok_backoff_for_tests()


def check_tiktok_403_backoff() -> None:
    """A TikTok 403 pauses every channel and logs one warning per pause."""
    import logging
    from unittest.mock import patch

    import multistream as ms

    class _Resp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    class _Session:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return self.responses.pop(0)

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    live = {"data": {"liveRoom": {"status": 2}}}
    handler = _Capture(level=logging.WARNING)
    ms.logger.addHandler(handler)
    ms.reset_tiktok_backoff_for_tests()
    fake = _Session([_Resp(403), _Resp(200, live)])
    try:
        with patch("multistream._SESSION", fake):
            raised = False
            try:
                ms._tiktok_online("lymantiktok")
            except ms.TikTokRateLimited:
                raised = True
            assert raised
            assert fake.calls == 1
            raised = False
            try:
                ms._tiktok_online("samuraikovlive")
            except ms.TikTokRateLimited as exc:
                raised = True
                assert "403" in str(exc)
            assert raised
            assert fake.calls == 1, "403 pause must skip the next TikTok channel"
            warns = [
                r
                for r in records
                if r.levelno == logging.WARNING and "403" in r.getMessage()
            ]
            assert len(warns) == 1, [r.getMessage() for r in warns]
            assert ms._TIKTOK_403_PAUSE_SEC >= 300.0
            assert ms._tiktok_pause_until > 0.0
            ms._tiktok_pause_until = 0.0
            assert ms._tiktok_online("lymantiktok") is True
            assert fake.calls == 2
    finally:
        ms.logger.removeHandler(handler)
        ms.reset_tiktok_backoff_for_tests()


def check_tiktok_proxy_direct_fallback() -> None:
    """A failed proxy request retries TikTok directly from the VPS."""
    from unittest.mock import patch

    import multistream as ms
    import requests

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": {"liveRoom": {"status": 2}}}

    class _Session:
        def __init__(self, fail_first: bool):
            self.fail_first = fail_first
            self.calls: list[dict] = []

        def get(self, *args, **kwargs):
            self.calls.append(kwargs)
            if self.fail_first and len(self.calls) == 1:
                raise requests.exceptions.ProxyError("proxy down")
            return _Resp()

    ms.reset_tiktok_backoff_for_tests()
    try:
        fake = _Session(fail_first=True)
        with patch("multistream._SESSION", fake), patch.object(
            ms, "_TIKTOK_PROXIES", {"http": "http://p", "https": "http://p"}
        ):
            assert ms._tiktok_online("someone") is True
        assert len(fake.calls) == 2
        assert fake.calls[0]["proxies"] is not None
        assert fake.calls[1]["proxies"] is None

        # Direct failure must still raise a transport error.
        class _AlwaysFail(_Session):
            def get(self, *args, **kwargs):
                self.calls.append(kwargs)
                raise requests.exceptions.ProxyError("proxy down")

        bad = _AlwaysFail(fail_first=True)
        raised = False
        try:
            with patch("multistream._SESSION", bad), patch.object(
                ms, "_TIKTOK_PROXIES", {"http": "http://p", "https": "http://p"}
            ):
                ms._tiktok_online("someone")
        except RuntimeError as exc:
            raised = "TikTok request failed" in str(exc)
        assert raised
        assert len(bad.calls) == 2
    finally:
        ms.reset_tiktok_backoff_for_tests()


def check_youtube_test_alert_uses_past_broadcast() -> None:
    """Offline YouTube test alert uses the newest past broadcast, not a later short."""
    from types import SimpleNamespace
    from unittest.mock import patch

    import multistream as ms
    from handlers.wizard import _render_sub_template
    import stream_platforms as sp
    from stream_platforms import youtube_stream_payload
    from multistream import MultistreamChannel

    _reset_youtube_probe()
    # live probe (uploads, no live, first-look search) then past scan + snippet
    responses = [
        (
            200,
            {
                "items": [
                    {"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}
                ]
            },
        ),
        (
            200,
            {
                "items": [
                    {"contentDetails": {"videoId": "short1"}},
                    {"contentDetails": {"videoId": "livepast"}},
                ]
            },
        ),
        (
            200,
            {
                "items": [
                    {"id": "short1", "snippet": {"liveBroadcastContent": "none"}},
                    {"id": "livepast", "snippet": {"liveBroadcastContent": "none"}},
                ]
            },
        ),
        (200, {"items": []}),  # search.list live, first look
        (
            200,
            {
                "items": [
                    {"contentDetails": {"videoId": "short1"}},
                    {"contentDetails": {"videoId": "livepast"}},
                ]
            },
        ),
        (
            200,
            {
                "items": [
                    {"id": "short1"},
                    {
                        "id": "livepast",
                        "liveStreamingDetails": {
                            "actualStartTime": "2026-12-18T10:25:19Z",
                            "actualEndTime": "2026-12-18T12:50:22Z",
                        },
                    },
                ]
            },
        ),
        (
            200,
            {
                "items": [
                    {
                        "id": "livepast",
                        "snippet": {
                            "title": "Grand Theft Auto VI (PS5) - Стрим#1",
                            "channelTitle": "Herbert West - RE-ANIMATOR",
                        },
                    }
                ]
            },
        ),
    ]
    fake = _FakeYouTubeSession(responses)
    with patch("multistream.YOUTUBE_API_KEY", "test-key"), patch(
        "multistream._SESSION", fake
    ):
        ch = MultistreamChannel(
            platform="youtube",
            url="https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxx",
            channel_id="UCxxxxxxxxxxxxxxxxxxxx",
            label="@herbertwest-reanimator998",
        )
        stream = youtube_stream_payload(ch, allow_past=True)
    assert stream is not None, fake.calls
    assert stream["id"] == "livepast", stream
    assert stream["url"] == "https://www.youtube.com/watch?v=livepast", stream
    assert stream["user_name"] == "Herbert West - RE-ANIMATOR", stream
    assert "Стрим#1" in stream["title"], stream

    sub = SimpleNamespace(
        message_template=(
            "На канале {username} началась трансляция!\n\n"
            "Стрим на YouTube {url}"
        ),
        stream_platform="youtube",
        twitch_user_id="ext:youtube:UCxxxxxxxxxxxxxxxxxxxx",
        stream_url="https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxx",
        multistream_channels="",
        owner_id=1,
        strip_name_mentions=False,
        faceit_player_id="",
    )
    with patch.object(sp, "external_channel_card", return_value={}):
        text = _render_sub_template(
            sub,
            stream["user_name"],
            "",
            stream["title"],
            stream=stream,
            lang="ru",
        )
    assert "Herbert West - RE-ANIMATOR" in text, text
    assert "https://www.youtube.com/watch?v=livepast" in text, text
    assert "/channel/" not in text, text
    _reset_youtube_probe()
