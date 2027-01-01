"""Core self-checks: analytics, twitch parse, templates, oauth, eventsub, posthog."""
import base64
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import SCHEDULE_CHECK_INTERVAL, parse_admin_user_ids
from links import parse_telegram_topic_link, chat_ref_to_id
from twitch import (
    FOLLOWS_SCOPE,
    SCHEDULE_SCOPE,
    WHISPERS_SCOPE,
    TwitchClient,
    filter_streams_for_watch,
    find_placeholder_typos,
    fix_placeholder_typos,
    normalize_ignore_keywords,
    merge_ignore_keywords,
    normalize_watch_tags,
    pick_random_streams,
    preview_stream_title,
    render_template,
    should_ignore_stream,
    stream_duration_minutes,
    stream_end_snapshot,
    accumulate_viewer_stats,
    strip_code_around_links,
    normalize_template_html,
    template_uses_html,
    twitch_status_fingerprint,
)
from translate import build_translations, markdown_to_telegram_html, translate_text
from bot import (
    _alert_history_item_url,
    _alert_history_nav_keyboard,
    _build_alert_history_chunks,
    _format_alert_history_block,
    _format_twitch_status_message,
    _format_vod_timestamp,
    _format_watch_vod_suggestions,
    _help_text,
    _is_link_preview_disabled,
    _is_http_timeout,
    _is_transient_network_error,
    _is_stale_callback_query,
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
    end_cover_stream,
    migrate_import_sync_subscriptions,
    needs_live_game_recheck,
    _format_pause_until,
    _user_notifications_paused,
)
from handlers.notifications import _end_alert_template_args, _offline_end_stream
from db import (
    AlertHistoryEntry,
    SqliteDatabase,
    WATCH_MAX_FILTERS,
    WatchPrefs,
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
from i18n import SUPPORTED_LOCALES, btn, format_duration_hm, t as tr
from health import (
    create_pending_login_state,
    parse_hostkey_login_payload,
    parse_posthog_issue_payload,
    pop_pending_login_state,
)
from telegram.error import BadRequest, Forbidden
from premium import FEATURE_IDS, purchasable_feature_ids
from telegram import LinkPreviewOptions, Message



def _check_metrics() -> None:
    import asyncio

    import metrics as metrics_mod

    assert metrics_mod.is_enabled() is False
    # While disabled every recorder is a no-op, not an error.
    metrics_mod.record_update("message", 0.01)
    metrics_mod.record_update_error("telegram_error_handler", "RuntimeError")
    metrics_mod.record_alert_delivery(
        alert_type="live", dest_type="dm", outcome="sent"
    )
    metrics_mod.record_broadcast_delivery(
        msg_type="bot_update", outcome="sent", count=1
    )
    metrics_mod.record_job("check_job", "ok", 0.01)
    metrics_mod.record_job_skip("check_job", "misfire")

    async def _ok(_context):
        return None

    assert metrics_mod.instrument_job("check_job", _ok) is _ok
    assert metrics_mod.instrument_update_loop is not None

    class _Recorder:
        def __init__(self) -> None:
            self.points: list[tuple[object, dict]] = []

        def add(self, value, attributes=None) -> None:
            self.points.append((value, dict(attributes or {})))

        def record(self, value, attributes=None) -> None:
            self.points.append((value, dict(attributes or {})))

    async def _boom(_context):
        raise RuntimeError("job failed")

    counter, histogram = _Recorder(), _Recorder()
    saved = (metrics_mod._enabled, metrics_mod._job_counter, metrics_mod._job_duration)
    metrics_mod._enabled = True
    metrics_mod._job_counter = counter
    metrics_mod._job_duration = histogram
    try:
        asyncio.run(metrics_mod.instrument_job("check_job", _ok)(None))
        assert counter.points == [(1, {"job_id": "check_job", "outcome": "ok"})]
        assert histogram.points[0][1]["job_id"] == "check_job"
        try:
            asyncio.run(metrics_mod.instrument_job("check_job", _boom)(None))
        except RuntimeError:
            pass
        else:
            raise AssertionError("instrument_job must re-raise job errors")
        assert counter.points[-1][1]["outcome"] == "error"
    finally:
        (
            metrics_mod._enabled,
            metrics_mod._job_counter,
            metrics_mod._job_duration,
        ) = saved


def _check_rgg_land() -> None:
    """RGG Land HTML scrape for {rgg_*} placeholders (permission 2026-12-16)."""
    import rgg_land as rgg
    from pathlib import Path as _RggPath

    _src = (
        _RggPath(__file__).resolve().parents[1] / "rgg_land.py"
    ).read_text(encoding="utf-8")
    # Gray area: public HTML only; upgrade path = official feed if RGG ships one.
    assert "rgg.land" in rgg.BASE_URL
    assert "Upgrade path" in _src
    assert "mar_light" in _src or "Permission" in _src
    assert "per-turn" in _src or "interaction" in _src

    # CodeQL py/bad-tag-filter: </script …> attrs/spaces; comments with newlines / --!>.
    stripped = rgg._strip_tags(
        '<script>alert(1)</script foo="bar">keep'
        "<!--\nsecret\n--!><p>ok</p>"
    )
    assert "alert" not in stripped
    assert "secret" not in stripped
    assert "keep" in stripped and "ok" in stripped

    sample_games = """
    <title>Таблица лидеров | RGG Land Зима 2026</title>
    <tbody>
    <tr class="MuiTableRow-root mui-1owvmzx"><td class="MuiTableCell-root MuiTableCell-body MuiTableCell-sizeSmall mui-gutycq"><div class="MuiTypography-root MuiTypography-body1 mui-156atab">1</div></td><td class="MuiTableCell-root MuiTableCell-body MuiTableCell-sizeSmall mui-1vekiqx"><a href="https://twitch.tv/unclebjorn">UncleBjorn</a></td><td class="MuiTableCell-root MuiTableCell-body MuiTableCell-sizeSmall mui-hiu67f">168</td><td class="MuiTableCell-root MuiTableCell-body MuiTableCell-sizeSmall mui-hiu67f"><span>-4</span></td><td class="MuiTableCell-root MuiTableCell-body MuiTableCell-sizeSmall mui-oj30zh"><span>My Friend Pedro (Steam)</span></td></tr>
    </tbody>
    """
    event, rows = rgg.parse_leaderboard(sample_games)
    assert event == "RGG Land Зима 2026"
    assert rows["unclebjorn"]["rank"] == "1"
    assert rows["unclebjorn"]["distance"] == "168"
    assert rows["unclebjorn"]["points"] == "-4"
    assert "Pedro" in rows["unclebjorn"]["game"]

    sample_player = """
    <h6>Ход <!-- -->19</h6>
    <p>Баланс очков на следующий ход<!-- -->:</p><p class="x">-4</p>
    <p>Клетка:</p><p class="y">13, 56</p>
    <p>Игры:</p>
    <svg aria-label="В процессе"></svg>My Friend Pedro</div><div>Steam</div>
    <h6>Ход <!-- -->18</h6>
    """
    detail = rgg.parse_player_page(sample_player)
    assert detail["turn"] == "19"
    assert detail["cell"] == "13, 56"
    assert detail["points"] == "-4"
    assert detail["in_progress"] == "1"
    assert detail.get("completed_only") != "1"
    assert "Pedro" in detail["game"]
    sample_completed = """
    <h6>Ход <!-- -->20</h6>
    <p>Клетка:</p><p class="y">1, 1</p>
    <p>Игры:</p>
    <svg aria-label="Пройдено"></svg>Old Game</div><div>Steam</div>
    <h6>Ход <!-- -->19</h6>
    """
    done = rgg.parse_player_page(sample_completed)
    assert done["in_progress"] != "1"
    assert done["completed_only"] == "1"
    assert done["game"] == "—"
    from twitch import helix_is_rgg_non_game_category

    assert helix_is_rgg_non_game_category("509658", "Just Chatting")
    assert helix_is_rgg_non_game_category("27284", "Retro")
    assert helix_is_rgg_non_game_category("", "retro")
    assert not helix_is_rgg_non_game_category("516575", "VALORANT")
    assert rgg.template_has_rgg_placeholder("{username} {rgg_game}")
    assert not rgg.template_has_rgg_placeholder("{username} {game}")
    assert rgg.stream_title_mentions_rgg("вечером RGG Land")
    assert rgg.stream_title_mentions_rgg("стрим ргг зима")
    assert rgg.stream_title_mentions_rgg("!РГГ ход 19")
    assert not rgg.stream_title_mentions_rgg("просто Just Chatting")
    assert not rgg.stream_title_mentions_rgg("")
    assert rgg.normalize_rgg_game_title("My Friend Pedro (Steam)") == "My Friend Pedro"
    assert rgg.normalize_rgg_game_title("Game (EGS) (Steam)") == "Game"
    assert rgg.normalize_rgg_game_title("—") == ""
    assert rgg.normalize_rgg_game_title("") == ""
    assert rgg.normalize_rgg_game_title("Plain Title") == "Plain Title"
    stripped = rgg.strip_rgg_placeholders(
        "{username} live\n{rgg_game}\n{url}\n"
    )
    assert "{rgg_game}" not in stripped
    assert "{username} live" in stripped and "{url}" in stripped
    assert rgg.strip_rgg_placeholders("{rgg_event}\n{username}") == "{username}"
    assert "{rgg_" not in rgg.strip_rgg_placeholders(
        "{username} · {rgg_game} · {rgg_turn}"
    )
    empty = rgg.empty_placeholders(login="Foo")
    assert empty["rgg_event"] == "—"
    assert empty["rgg_url"].endswith("/games/foo")
    from twitch import _TEMPLATE_PLACEHOLDERS

    for key in rgg.RGG_PLACEHOLDERS:
        assert key in _TEMPLATE_PLACEHOLDERS
    assert "stream_title_mentions_rgg" in _src
    assert "strip_rgg_placeholders" in _src
    assert "category-change" in _src or "category change" in _src.lower()

    from handlers.rgg_live_update import rgg_game_change_events

    last: dict[str, str] = {}
    # Prime: first observation must not alert.
    assert (
        rgg_game_change_events(
            last,
            {"1": "Game A"},
            primed=False,
            helix_changed=set(),
            live_uids={"1"},
            rgg_title_uids={"1"},
        )
        == []
    )
    assert last["1"] == "Game A"
    last["1"] = "Game A"
    assert rgg_game_change_events(
        last,
        {"1": "Game B"},
        primed=True,
        helix_changed=set(),
        live_uids={"1"},
        rgg_title_uids={"1"},
    ) == ["1"]
    assert last["1"] == "Game B"
    # Helix already fired → sync state, no RGG alert.
    assert (
        rgg_game_change_events(
            last,
            {"1": "Game C"},
            primed=True,
            helix_changed={"1"},
            live_uids={"1"},
            rgg_title_uids={"1"},
        )
        == []
    )
    assert last["1"] == "Game C"
    # Empty / dash does not advance or alert.
    assert (
        rgg_game_change_events(
            last,
            {"1": "—"},
            primed=True,
            helix_changed=set(),
            live_uids={"1"},
            rgg_title_uids={"1"},
        )
        == []
    )
    assert last["1"] == "Game C"
    # Offline / title without RGG drops state.
    rgg_game_change_events(
        last,
        {},
        primed=True,
        helix_changed=set(),
        live_uids=set(),
        rgg_title_uids=set(),
    )
    assert "1" not in last

    # A timeout must not blank a previously good page for the full 180 s TTL.
    import requests as _rgg_requests
    from unittest.mock import patch as _rgg_patch

    class _RggTimeoutSession:
        def get(self, *args, **kwargs):
            raise _rgg_requests.ConnectTimeout("rgg timeout")

    rgg.clear_caches()
    rgg._page_cache["/games"] = (rgg.time.monotonic() - 1.0, sample_games)
    rgg._leaderboard_cache = (
        rgg.time.monotonic() - 1.0,
        "RGG Land Зима 2026",
        {"unclebjorn": {"rank": "1", "game": "Pedro", "distance": "1", "points": "0"}},
    )
    with _rgg_patch.object(rgg, "_SESSION", _RggTimeoutSession()):
        kept = rgg._fetch_html("/games")
        assert kept == sample_games
        expires_at, cached_html = rgg._page_cache["/games"]
        assert cached_html == sample_games
        assert expires_at - rgg.time.monotonic() <= rgg._PAGE_FAIL_TTL_SEC + 1.0
        event, rows = rgg._get_leaderboard(force=True)
        assert "unclebjorn" in rows
        assert event == "RGG Land Зима 2026"
    rgg.clear_caches()
    with _rgg_patch.object(rgg, "_SESSION", _RggTimeoutSession()):
        assert rgg._fetch_html("/games") is None
        expires_at, cached_html = rgg._page_cache["/games"]
        assert cached_html is None
        assert expires_at - rgg.time.monotonic() <= rgg._PAGE_FAIL_TTL_SEC + 1.0
        assert expires_at - rgg.time.monotonic() < rgg._PAGE_TTL_SEC
    rgg.clear_caches()


def _check_gaugedb_timeout_retry() -> None:
    """A GaugeDB connect timeout is retried; a later success is returned."""
    import requests as _gdb_requests
    from unittest.mock import patch as _gdb_patch

    import gaugedb as gaugedb_mod

    class _Resp:
        status_code = 200
        content = b'{"ok": true}'
        text = '{"ok": true}'
        headers: dict[str, str] = {}

        def json(self):
            return {"ok": True}

    class _Session:
        def __init__(self, failures):
            self.failures = failures
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                raise _gdb_requests.ConnectTimeout("gaugedb timeout")
            return _Resp()

    with (
        _gdb_patch.object(gaugedb_mod, "GAUGEDB_API_KEY", "test"),
        _gdb_patch.object(gaugedb_mod.time, "sleep", lambda _s: None),
    ):
        flaky = _Session(1)
        with _gdb_patch.object(gaugedb_mod, "_SESSION", flaky):
            assert gaugedb_mod._request("/apps/prices") == {"ok": True}
            assert flaky.calls == 2
        down = _Session(3)
        with _gdb_patch.object(gaugedb_mod, "_SESSION", down):
            raised = False
            try:
                gaugedb_mod._request("/apps/prices")
            except gaugedb_mod.GaugeDBError:
                raised = True
            assert raised
            assert down.calls == 3


def _check_vod_proxy() -> None:
    import vod_proxy

    # Gray-area guardrail: GQL only for public-VOD playback token + metadata.
    from pathlib import Path as _VpPath

    _vp_src = (
        _VpPath(__file__).resolve().parents[1] / "vod_proxy.py"
    ).read_text(encoding="utf-8")
    assert "videoPlaybackAccessToken" in _vp_src
    assert "Upgrade path" in _vp_src

    assert vod_proxy.parse_vod_id("https://www.twitch.tv/videos/2925935344") == "2925935344"
    assert vod_proxy.parse_vod_id("https://www.twitch.tv/videos/123?t=1h2m3s") == "123"
    assert vod_proxy.parse_vod_id("12345") == "12345"
    assert vod_proxy.parse_vod_id("https://www.twitch.tv/kinomaks") is None
    assert vod_proxy.parse_vod_id("https://clips.twitch.tv/SomeClip") is None
    assert vod_proxy.parse_vod_id("") is None
    assert vod_proxy.format_duration(12862) == "3:34:22"
    assert vod_proxy.format_duration(65) == "1:05"

    # Page token: roundtrip, 24h expiry, tamper-proof.
    token = vod_proxy.create_page_token("2925935344", 42, lang="ru", now=1_000_000)
    payload = vod_proxy.parse_page_token(token, now=1_000_100)
    assert payload is not None
    assert payload["v"] == "2925935344" and payload["o"] == 42
    assert payload["e"] == 1_000_000 + vod_proxy.PAGE_TTL_SEC
    _payload, expired = vod_proxy.parse_page_token_detailed(
        token, now=1_000_000 + vod_proxy.PAGE_TTL_SEC + 1
    )
    assert expired
    assert vod_proxy.parse_page_token(token, now=1_000_000 + vod_proxy.PAGE_TTL_SEC + 1) is None
    assert vod_proxy.parse_page_token(token + "x", now=1_000_100) is None
    assert vod_proxy.parse_page_token("not-a-token", now=1_000_100) is None

    # Segment refs: signed + Twitch-CDN allowlist only (no open proxy).
    seg = "https://dgeft87wbj63p.cloudfront.net/abc/0.ts?Expires=1&Signature=x"
    ref = vod_proxy.encode_segment_ref(seg)
    assert vod_proxy.decode_segment_ref(ref) == seg
    assert vod_proxy.decode_segment_ref(ref + "x") is None
    assert (
        vod_proxy.decode_segment_ref(
            vod_proxy.encode_segment_ref("https://evil.example.com/0.ts")
        )
        is None
    )
    assert (
        vod_proxy.decode_segment_ref(
            vod_proxy.encode_segment_ref("http://d1.cloudfront.net/0.ts")
        )
        is None
    )

    # Variant playlist rewrite: relative + absolute segments and MAP go via us.
    variant_url = "https://d1.cloudfront.net/vod/abc/480p/index.m3u8"
    text = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:10.0,\nseg0.ts\n"
        "#EXTINF:10.0,\nhttps://d1.cloudfront.net/vod/abc/480p/seg1.ts?sig=1\n"
    )
    out = vod_proxy.rewrite_variant_playlist(text, variant_url, "/vod/p/T/seg/")
    out_lines = [ln for ln in out.splitlines() if "/seg/" in ln]
    assert len(out_lines) == 3
    import re as _re_vp

    decoded = [
        vod_proxy.decode_segment_ref(_re_vp.search(r"seg/([A-Za-z0-9_.\-]+)", ln).group(1))
        for ln in out_lines
    ]
    assert decoded[0] == "https://d1.cloudfront.net/vod/abc/480p/init.mp4"
    assert decoded[1] == "https://d1.cloudfront.net/vod/abc/480p/seg0.ts"
    assert decoded[2] == "https://d1.cloudfront.net/vod/abc/480p/seg1.ts?sig=1"
    assert "#EXT-X-TARGETDURATION:10" in out

    # Master playlist: every variant exposed, no upstream host, no quality cap.
    fake = vod_proxy._Playback(
        token_value="t",
        signature="s",
        variants=[
            {"bandwidth": 6350000, "resolution": "1920x1080", "codecs": "avc1.1", "frame_rate": "59.966", "uri": "https://d1.cloudfront.net/x/voddir/chunked/index.m3u8"},
            {"bandwidth": 1440000, "resolution": "852x480", "codecs": "avc1.2", "frame_rate": "30.0", "uri": "https://d1.cloudfront.net/x/voddir/480p/index.m3u8"},
        ],
        cache_until=9e18,
    )
    saved = vod_proxy.get_playback
    vod_proxy.get_playback = lambda _vid, force=False: fake  # type: ignore[misc]
    try:
        master = vod_proxy.build_master_playlist("2925935344", "/vod/p/T")
    finally:
        vod_proxy.get_playback = saved  # type: ignore[misc]
    assert "/vod/p/T/v/0.m3u8" in master and "/vod/p/T/v/1.m3u8" in master
    assert "1920x1080" in master and "cloudfront" not in master

    # HTTP route shape (health.py): page / master / variant / segment.
    from health import _VOD_PROXY_PATH_RE

    assert _VOD_PROXY_PATH_RE.match(f"/vod/p/{token}")
    assert _VOD_PROXY_PATH_RE.match(f"/vod/p/{token}/master.m3u8")
    assert _VOD_PROXY_PATH_RE.match(f"/vod/p/{token}/v/0.m3u8")
    assert _VOD_PROXY_PATH_RE.match(f"/vod/p/{token}/seg/{ref}")
    assert not _VOD_PROXY_PATH_RE.match("/vod/p/short")

    # Player page: hot-editable template file + footer (bot credit, 24h note).
    assert vod_proxy._TEMPLATE_PATH.is_file()
    _info = {
        "title": "T <x>",
        "display_name": "Chan",
        "login": "chan",
        "vod_id": "2925935344",
        "duration_sec": 65,
        "thumbnail": "",
    }
    _page = vod_proxy.vod_page_html(info=_info, token=token, lang="ru").decode()
    assert "%%" not in _page
    assert "Страница создана с помощью бота" in _page
    assert 'href="https://twitchbot.games/"' in _page
    assert ">Twitch X Telegram</a>" in _page
    assert "Ссылка на эту страницу действует 24 часа с момента создания." in _page
    assert "Видео с Twitch.tv — смотреть оригинал" in _page
    assert "Не аффилировано с Twitch." in _page
    assert "T &lt;x&gt;" in _page
    # Theatre mode toggle (button + hotkey + persisted choice in template JS).
    assert 'id="theatre"' in _page and "Режим кинотеатра" in _page
    assert "vod-theatre" in _page and "body.theatre" in _page
    assert vod_proxy.page_text("en")["theatre"] == "Theatre mode"
    for _lang in ("en", "uk", "it", "es"):
        _p = vod_proxy.vod_page_html(info=_info, token=token, lang=_lang).decode()
        assert "%%" not in _p and "Twitch X Telegram" in _p
        assert vod_proxy.page_text(_lang)["created_with"].strip()

    # Chapters from bot category marks: build + render + DB roundtrip.
    from datetime import datetime as _dt_vp, timezone as _tz_vp

    def _iso(ts: float) -> str:
        return _dt_vp.fromtimestamp(ts, tz=_tz_vp.utc).isoformat()

    _t0 = 1_700_000_000.0
    _marks = [
        {"kind": "start", "game_name": "Just Chatting", "prev_game_name": "",
         "marked_at": _iso(_t0)},
        {"kind": "change", "game_name": "GTA V", "prev_game_name": "Just Chatting",
         "marked_at": _iso(_t0 + 600)},
        {"kind": "change", "game_name": "GTA V", "prev_game_name": "GTA V",
         "marked_at": _iso(_t0 + 900)},
        {"kind": "change", "game_name": "Minecraft", "prev_game_name": "GTA V",
         "marked_at": _iso(_t0 + 1800)},
    ]
    _ch = vod_proxy.build_chapters(
        _marks, stream_start_ts=_t0, duration_sec=3600, fallback_game="X"
    )
    assert _ch == [
        {"start": 0, "label": "Just Chatting"},
        {"start": 600, "label": "GTA V"},
        {"start": 1800, "label": "Minecraft"},
    ], _ch
    # No real change -> no chapters; change-only marks keep the prev label first.
    assert vod_proxy.build_chapters(
        _marks[:1], stream_start_ts=_t0, duration_sec=3600
    ) == []
    _ch2 = vod_proxy.build_chapters(
        _marks[1:], stream_start_ts=_t0, duration_sec=3600
    )
    assert _ch2[0] == {"start": 0, "label": "Just Chatting"}, _ch2
    _page_ch = vod_proxy.vod_page_html(
        info=_info, token=token, lang="ru", chapters=_ch
    ).decode()
    assert "%%" not in _page_ch and 'data-start="600"' in _page_ch
    assert "Категории" in _page_ch and "GTA V" in _page_ch
    assert 'class="chbar"' not in _page
    import tempfile as _tf_marks

    from db.sqlite import SqliteDatabase as _SqliteDb

    with _tf_marks.TemporaryDirectory() as _td:
        _db = _SqliteDb(_VpPath(_td) / "marks.db")
        _db.add_stream_category_mark(
            twitch_user_id="1", login="chan", stream_id="S1", kind="start",
            marked_at=_iso(_t0), game_name="Just Chatting",
        )
        _db.add_stream_category_mark(
            twitch_user_id="1", login="chan", stream_id="S1", kind="change",
            marked_at=_iso(_t0 + 60), game_name="GTA V",
            prev_game_name="Just Chatting",
        )
        _db.add_stream_category_mark(
            twitch_user_id="2", login="other", stream_id="S2", kind="start",
            marked_at=_iso(_t0), game_name="Dota 2",
        )
        _rows = _db.list_stream_category_marks(stream_id="S1")
        assert [r.kind for r in _rows] == ["start", "change"]
        assert _rows[1].prev_game_name == "Just Chatting"
        assert vod_proxy.build_chapters(
            _rows, stream_start_ts=_t0, duration_sec=3600
        ) == [
            {"start": 0, "label": "Just Chatting"},
            {"start": 60, "label": "GTA V"},
        ]
        assert _db.prune_stream_category_marks(_iso(_t0 + 30)) == 2
        assert len(_db.list_stream_category_marks(stream_id="S1")) == 1

        # Generated VOD links: only the owner's unexpired links are listed.
        _now = 1_700_100_000
        _db.add_vod_proxy_link(
            user_id=7, vod_id="111", title="Old VOD", token="tok-old",
            created_at=_now - 200, expires_at=_now - 1,
        )
        _db.add_vod_proxy_link(
            user_id=7, vod_id="222", title="Live VOD", token="tok-live",
            created_at=_now - 100, expires_at=_now + 1000,
        )
        _db.add_vod_proxy_link(
            user_id=8, vod_id="333", title="Other user", token="tok-other",
            created_at=_now - 100, expires_at=_now + 1000,
        )
        _links = _db.list_active_vod_proxy_links(7, now=_now)
        assert [(x.vod_id, x.title, x.token) for x in _links] == [
            ("222", "Live VOD", "tok-live")
        ]

    # Marks retention = max VOD availability (60 days).
    from handlers.notifications import _CATEGORY_MARKS_RETENTION_DAYS

    assert _CATEGORY_MARKS_RETENTION_DAYS == 60

    # Seek bar + storyboard preview + stop-point memory in the player page.
    assert 'id="seek"' in _page and "vod-pos-" in _page
    assert "storyboard.json" in _page and "seekFrame" in _page
    # Exactly one seek bar: native timeline hidden outside fullscreen
    # (in Firefox the custom bar is hidden instead).
    assert "-webkit-media-controls-timeline" in _page
    assert "-moz-appearance" in _page and ":fullscreen" in _page
    # Audio on by default: autoplay rejection must not force-mute.
    assert "video.muted = false" in _page and "video.muted = true" not in _page
    assert _VOD_PROXY_PATH_RE.match(f"/vod/p/{token}/storyboard.json")

    # Storyboard JSON: sprite URLs rewritten via the seg proxy (allowlisted).
    _fake_board = [
        {"count": 4, "width": 160, "height": 90, "cols": 2, "rows": 2,
         "interval": 60, "quality": "low", "images": ["2925935344-low-0.jpg"]},
        {"count": 4, "width": 220, "height": 124, "cols": 2, "rows": 2,
         "interval": 60, "quality": "high",
         "images": ["2925935344-high-0.jpg", "2925935344-high-1.jpg"]},
    ]

    class _FakeResp:
        status_code = 200

        @staticmethod
        def json():
            return _fake_board

    class _FakeSession:
        @staticmethod
        def get(url, **_kw):
            assert url.endswith("/storyboards/2925935344-info.json"), url
            return _FakeResp()

    _saved_session = vod_proxy._session
    _saved_playback = vod_proxy.get_playback
    vod_proxy._session = _FakeSession()  # type: ignore[misc]
    vod_proxy.get_playback = lambda _vid, force=False: fake  # type: ignore[misc]
    vod_proxy._storyboard_cache.clear()
    try:
        _sb_raw = vod_proxy.build_storyboard_json("2925935344", "/vod/p/T/seg/")
    finally:
        vod_proxy._session = _saved_session  # type: ignore[misc]
        vod_proxy.get_playback = _saved_playback  # type: ignore[misc]
        vod_proxy._storyboard_cache.clear()
    assert _sb_raw is not None
    _sb = json.loads(_sb_raw)
    assert _sb["interval"] == 60 and _sb["width"] == 220  # "high" preferred
    assert len(_sb["images"]) == 2
    _sb_ref = _sb["images"][0].rsplit("/seg/", 1)[1]
    assert vod_proxy.decode_segment_ref(_sb_ref) == (
        "https://d1.cloudfront.net/x/voddir/storyboards/2925935344-high-0.jpg"
    )

    # Template hot reload: editing the file changes the next render (no restart).
    import os as _os_vp
    import tempfile as _tf_vp

    _tmp = _VpPath(_tf_vp.mkdtemp()) / "player.html"
    _tmp.write_text("V1 %%TITLE%%", encoding="utf-8")
    _saved_path, _saved_cache = vod_proxy._TEMPLATE_PATH, vod_proxy._template_cache
    try:
        vod_proxy._TEMPLATE_PATH = _tmp  # type: ignore[misc]
        vod_proxy._template_cache = None
        assert vod_proxy.vod_page_html(info=_info, token=token, lang="ru").startswith(b"V1")
        _tmp.write_text("V2 %%TITLE%%", encoding="utf-8")
        _st = _tmp.stat()
        _os_vp.utime(_tmp, (_st.st_atime, _st.st_mtime + 2))
        assert vod_proxy.vod_page_html(info=_info, token=token, lang="ru").startswith(b"V2")
    finally:
        vod_proxy._TEMPLATE_PATH = _saved_path  # type: ignore[misc]
        vod_proxy._template_cache = _saved_cache


def check_core() -> None:
    import analytics as analytics_mod

    assert analytics_mod.distinct_id(1) == analytics_mod.distinct_id(1)
    assert analytics_mod.distinct_id(1) != analytics_mod.distinct_id(2)
    analytics_mod.capture(1, "self_check_noop")
    analytics_mod.capture_exception(RuntimeError("self_check"), user_id=1)
    _check_metrics()
    _check_vod_proxy()
    _check_rgg_land()
    _check_gaugedb_timeout_retry()

    from ai_clips import (
        CHAT_LAG_SEC,
        CLIP_PHRASE_RE,
        ChatMessage,
        ClipCandidate,
        LoudPeak,
        classify_chat_reaction,
        find_loud_peaks,
        find_message_spikes,
        find_phrase_peaks,
        format_clip_timecode,
        merge_clip_candidates,
        parse_helix_duration,
        parse_rerank_order,
    )
    from clip_compilation import (
        TOKEN_RE,
        clip_mp4_url,
        parse_period,
        period_window,
        public_compilation_url,
        select_clips_by_views,
    )

    assert parse_helix_duration("1h2m3s") == 3723
    assert parse_helix_duration("45s") == 45
    assert format_clip_timecode(0) == "0:00:00"
    assert format_clip_timecode(65) == "0:01:05"
    assert format_clip_timecode(3723) == "1:02:03"
    rms = [1.0] * 40 + [100.0] * 30 + [1.0] * 40 + [80.0] * 30 + [1.0] * 50
    peaks = find_loud_peaks(rms, n=5, duration=30, min_gap=60)
    assert len(peaks) >= 2
    # Silence→explosion scores higher than flat mid-loud of same length.
    quiet_then_loud = [1.0] * 20 + [120.0] * 10
    flat_mid = [40.0] * 30
    shaped = find_loud_peaks(
        quiet_then_loud + [1.0] * 40 + flat_mid + [1.0] * 40,
        n=2,
        duration=30,
        min_gap=60,
    )
    by_end = {p.vod_offset: p.score for p in shaped}
    assert 30 in by_end and 100 in by_end
    assert by_end[30] > by_end[100]
    assert "ai_clips" in FEATURE_IDS
    assert "ai_clips" in purchasable_feature_ids()

    assert parse_period("7d") == "7d"
    assert parse_period("nope") is None
    start, end = period_window("24h")
    assert (end - start).total_seconds() == 24 * 3600
    assert clip_mp4_url(
        "https://clips-media-assets2.twitch.tv/AT-foo-preview-480x272.jpg"
    ) == "https://clips-media-assets2.twitch.tv/AT-foo.mp4"
    assert clip_mp4_url("https://example.com/x.jpg") is None
    ranked = select_clips_by_views(
        [
            {
                "id": "low",
                "duration": 30,
                "view_count": 1,
                "thumbnail_url": "https://x/-preview-1.jpg",
                "url": "https://clips.twitch.tv/low",
                "title": "low",
            },
            {
                "id": "high",
                "duration": 40,
                "view_count": 99,
                "thumbnail_url": "https://x/-preview-1.jpg",
                "url": "https://clips.twitch.tv/high",
                "title": "high",
            },
            {
                "id": "mid",
                "duration": 500,
                "view_count": 50,
                "thumbnail_url": "https://x/-preview-1.jpg",
                "url": "https://clips.twitch.tv/mid",
                "title": "mid",
            },
        ],
        max_duration_sec=60,
    )
    assert [c.clip_id for c in ranked] == ["high", "mid"]
    assert TOKEN_RE.match("a" * 24)
    assert not TOKEN_RE.match("short")
    from unittest.mock import patch as _patch_pub

    with _patch_pub("config.PUBLIC_BASE_URL", "https://bot.example"):
        assert public_compilation_url("a" * 24).endswith(
            "/media/compilations/" + "a" * 24 + ".mp4"
        )
        assert public_compilation_url("bad!") == ""

    # Phrase regex: mid-word, case-insensitive EN/RU.
    assert CLIP_PHRASE_RE.search("makeAClipNow")
    assert CLIP_PHRASE_RE.search("СУПЕРКлип!!!")
    assert CLIP_PHRASE_RE.search("CLIP")
    assert not CLIP_PHRASE_RE.search("hello world")
    assert classify_chat_reaction("POGGERS") == "hype"
    assert classify_chat_reaction("KEKW lmao") == "funny"
    assert classify_chat_reaction("clip that please") == "clip_ask"
    assert classify_chat_reaction("hello chat") is None
    assert parse_rerank_order("3,1,2", 3) == [3, 1, 2]
    assert parse_rerank_order("1,2", 3) is None
    assert parse_rerank_order("best is 2 then 1 then 3", 3) == [2, 1, 3]

    msgs = [
        ChatMessage(40, "please clip this"),
        ChatMessage(50, "клип ещё"),  # within 5 min of first → dropped
        ChatMessage(400, "another CLIP"),
    ]
    phrases = find_phrase_peaks(msgs, duration=30, dedup_sec=300)
    assert [p.vod_offset for p in phrases] == [40, 400]
    assert all(p.source == "phrase" for p in phrases)

    # Message spikes: unique chatters + relative baseline + chat lag.
    spike_msgs = [ChatMessage(float(t), "x") for t in range(0, 600, 30)]
    spike_msgs += [ChatMessage(300.0 + i * 0.2, "spam") for i in range(20)]
    spikes = find_message_spikes(spike_msgs, n=5, duration=30, min_gap=60)
    assert spikes and spikes[0].source == "spike"
    assert spikes[0].vod_offset == 330 - CHAT_LAG_SEC
    # Same chatter spam is not a unique-chatter spike.
    same_user = [ChatMessage(float(t), "x", chatter_id="u1") for t in range(0, 600, 30)]
    same_user += [
        ChatMessage(300.0 + i * 0.2, "spam", chatter_id="u1") for i in range(20)
    ]
    assert find_message_spikes(same_user, n=5, duration=30, min_gap=60) == []
    # Reaction burst beats a plain burst of equal unique size (score).
    plain_burst = [
        ChatMessage(float(t), "hi", chatter_id=f"p{t}") for t in range(0, 300, 30)
    ] + [
        ChatMessage(300.0 + i * 0.1, "ok", chatter_id=f"a{i}") for i in range(8)
    ]
    hype_burst = [
        ChatMessage(float(t), "hi", chatter_id=f"p{t}") for t in range(0, 300, 30)
    ] + [
        ChatMessage(300.0 + i * 0.1, "POGGERS", chatter_id=f"b{i}") for i in range(8)
    ]
    plain_spikes = find_message_spikes(plain_burst, n=1, duration=30, min_gap=60)
    hype_spikes = find_message_spikes(hype_burst, n=1, duration=30, min_gap=60)
    assert plain_spikes and hype_spikes
    assert hype_spikes[0].score > plain_spikes[0].score

    # Merge priority: phrase → emotion → game → audio → spike.
    from ai_clips import (
        category_is_action_game,
        chat_game_keyword_hits,
        collapse_candidate_series,
        normalize_clip_source,
        parse_context_label,
        parse_emotion_score,
        promote_spikes_to_game,
    )

    assert parse_emotion_score("4") == 4
    assert parse_emotion_score("Score: 5/5") == 5
    assert parse_emotion_score("nope") is None
    assert parse_context_label("game") == "game"
    assert parse_context_label("CHAT please") == "chat"
    assert parse_context_label("maybe") is None
    assert normalize_clip_source("asr") == "emotion"
    assert chat_game_keyword_hits("nice clutch and килл") >= 2
    assert chat_game_keyword_hits("hello hi") == 0
    assert category_is_action_game("PUBG: BATTLEGROUNDS")
    assert category_is_action_game("Just Chatting") is False
    # Lexicon + loudness promote spike → game without Groq.
    heur_msgs = [
        ChatMessage(290.0, "CLUTCH???"),
        ChatMessage(295.0, "килл"),
        ChatMessage(298.0, "ACE"),
    ]
    heur_spikes = [ClipCandidate(300, 12.0, "spike")]
    heur_audio = [LoudPeak(vod_offset=305, score=50.0)]
    heur_game, heur_remain = promote_spikes_to_game(
        heur_msgs, heur_spikes, heur_audio, category="Valorant"
    )
    assert len(heur_game) == 1 and heur_game[0].source == "game"
    assert heur_remain == []
    # Social spike stays spike.
    social_game, social_remain = promote_spikes_to_game(
        [ChatMessage(100.0, "hi"), ChatMessage(101.0, "LUL")],
        [ClipCandidate(120, 20.0, "spike")],
        [],
        category="Just Chatting",
    )
    assert social_game == [] and len(social_remain) == 1
    # Series collapse: nearby game beats → one window after last + post.
    collapsed = collapse_candidate_series(
        [
            ClipCandidate(100, 3.0, "game"),
            ClipCandidate(112, 5.0, "game"),
            ClipCandidate(200, 2.0, "game"),
        ],
        gap_sec=20,
        post_sec=4,
    )
    assert [c.vod_offset for c in collapsed] == [116, 200]
    assert collapsed[0].score == 6.0  # best 5 + (2-1)
    from ai_clips import GROQ_CONTEXT_PROMPT

    ctx_prompt = GROQ_CONTEXT_PROMPT.format(
        category="Escape from Tarkov",
        title="Стрим 14 !glist",
        text="POGGERS\nACE",
    )
    assert "Escape from Tarkov" in ctx_prompt
    assert "Стрим 14 !glist" in ctx_prompt
    assert "POGGERS" in ctx_prompt
    assert "kills/clutches" in ctx_prompt

    merged = merge_clip_candidates(
        [ClipCandidate(90, 1.0, "phrase")],
        [ClipCandidate(200, 5.0, "emotion")],
        [ClipCandidate(320, 10.0, "game")],
        [LoudPeak(vod_offset=450, score=99.0)],
        [ClipCandidate(560, 8.0, "spike")],
        n=5,
        duration=30,
        min_gap=60,
    )
    assert [c.source for c in merged] == [
        "phrase",
        "emotion",
        "game",
        "audio",
        "spike",
    ]
    assert [c.vod_offset for c in merged] == [90, 200, 320, 450, 560]
    # Gray area: VOD chat via unofficial GQL (api-license-compliance exception).
    assert "gql.twitch.tv" in __import__("ai_clips")._GQL_URL
    # Phrase wins over nearby audio/spike when gap conflicts.
    conflict = merge_clip_candidates(
        [ClipCandidate(100, 1.0, "phrase")],
        [],
        [],
        [LoudPeak(vod_offset=120, score=99.0)],
        [ClipCandidate(110, 50.0, "spike")],
        n=5,
        duration=30,
        min_gap=60,
    )
    assert len(conflict) == 1 and conflict[0].source == "phrase"
    # Emotion beats game/audio when both fit.
    emotion_over = merge_clip_candidates(
        [],
        [ClipCandidate(80, 4.0, "emotion")],
        [ClipCandidate(320, 10.0, "game")],
        [],
        [ClipCandidate(450, 8.0, "spike")],
        n=5,
        duration=30,
        min_gap=60,
    )
    assert [c.source for c in emotion_over] == ["emotion", "game", "spike"]
    # Existing Helix clip on VOD → skip that candidate, take next.
    from ai_clips import filter_unoccupied, helix_vod_clip_starts

    assert helix_vod_clip_starts([{"vod_offset": 70}, {"vod_offset": "x"}]) == [70]
    # phrase at end=90 → start=60; occupied start=70 within gap 60 → skipped.
    skip_existing = merge_clip_candidates(
        [ClipCandidate(90, 1.0, "phrase"), ClipCandidate(400, 1.0, "phrase")],
        [],
        [],
        [],
        [],
        n=5,
        duration=30,
        min_gap=60,
        occupied_starts=[70],
    )
    assert [c.vod_offset for c in skip_existing] == [400]
    assert len(filter_unoccupied([ClipCandidate(90, 1.0, "phrase")], [70])) == 0
    import os as _os
    import time as _time

    import ai_clips as _ai_clips_mod
    from ai_clips import (
        emotion_asr_ready,
        groq_api_ready,
        groq_asr_ready,
        groq_rate_limited,
        groq_stt_rate_limited,
    )
    from asr_route import choose_asr_backend

    _ai_clips_mod._groq_rate_limited_at = None
    # Without GROQ_API_KEY Groq path is off (no crash).
    assert groq_asr_ready() is False or bool(_os.environ.get("GROQ_API_KEY"))
    _prev_groq = _os.environ.get("GROQ_API_KEY")
    _os.environ["GROQ_API_KEY"] = "self_check_groq_sticky"
    try:
        _ai_clips_mod._mark_groq_rate_limited()
        assert groq_rate_limited() is True
        assert groq_api_ready() is False
        _ai_clips_mod._groq_rate_limited_at = (
            _time.monotonic() - _ai_clips_mod._GROQ_RATE_LIMIT_STICKY_SEC - 1
        )
        assert groq_rate_limited() is False
        assert groq_api_ready() is True
    finally:
        _ai_clips_mod._groq_rate_limited_at = None
        if _prev_groq is None:
            _os.environ.pop("GROQ_API_KEY", None)
        else:
            _os.environ["GROQ_API_KEY"] = _prev_groq

    assert choose_asr_backend(lid_lang="ru", lid_prob=0.92, lid_ok=True) == "gigaam"
    assert choose_asr_backend(lid_lang="uk", lid_prob=0.92, lid_ok=True) == "whisper"
    assert (
        choose_asr_backend(
            lid_lang="en", lid_prob=0.2, helix_lang="de", lid_ok=True
        )
        == "whisper"
    )
    assert (
        choose_asr_backend(lid_ok=False, helix_lang="ru") == "gigaam"
    )
    _ai_clips_mod._groq_stt_rate_limited_at = None
    _prev_groq = _os.environ.get("GROQ_API_KEY")
    _prev_sidecar = _os.environ.get("ASR_SIDECAR_URL")
    _os.environ["GROQ_API_KEY"] = "self_check_groq_stt_sticky"
    _os.environ.pop("ASR_SIDECAR_URL", None)
    try:
        _ai_clips_mod._mark_groq_stt_rate_limited()
        assert groq_stt_rate_limited() is True
        assert groq_api_ready() is True
        assert groq_asr_ready() is False
        if _ai_clips_mod.ai_clips_ready():
            assert emotion_asr_ready() is False
    finally:
        _ai_clips_mod._groq_stt_rate_limited_at = None
        if _prev_groq is None:
            _os.environ.pop("GROQ_API_KEY", None)
        else:
            _os.environ["GROQ_API_KEY"] = _prev_groq
        if _prev_sidecar is None:
            _os.environ.pop("ASR_SIDECAR_URL", None)
        else:
            _os.environ["ASR_SIDECAR_URL"] = _prev_sidecar

    import requests as _rq_stt
    import tempfile as _stt_tempfile
    from unittest.mock import patch as _stt_patch
    from ai_clips import GroqUnavailable as _GroqUnavailable

    class _SttResp:
        status_code = 200
        content = b'{"text":"hello"}'
        text = '{"text":"hello"}'

        def json(self) -> dict[str, str]:
            return {"text": "hello"}

    _prev_groq = _os.environ.get("GROQ_API_KEY")
    _os.environ["GROQ_API_KEY"] = "self_check_groq_stt"
    try:
        with _stt_tempfile.NamedTemporaryFile(suffix=".mp3") as _stt_fh:
            _stt_path = Path(_stt_fh.name)
            _stt_fh.write(b"ID3selfcheck")
            _stt_fh.flush()
            _stt_calls: list[object] = []

            def _stt_retry_ok(*_a: object, **kwargs: object) -> _SttResp:
                _stt_calls.append(kwargs.get("timeout"))
                if len(_stt_calls) == 1:
                    raise _rq_stt.exceptions.ConnectTimeout("connect")
                return _SttResp()

            with _stt_patch("requests.post", side_effect=_stt_retry_ok):
                assert _ai_clips_mod._groq_transcribe(_stt_path) == "hello"
            assert _stt_calls == [
                (
                    _ai_clips_mod._GROQ_CONNECT_TIMEOUT_SEC,
                    _ai_clips_mod._GROQ_STT_READ_TIMEOUT_SEC,
                ),
                (
                    _ai_clips_mod._GROQ_CONNECT_TIMEOUT_SEC,
                    _ai_clips_mod._GROQ_STT_READ_TIMEOUT_SEC,
                ),
            ]

            _stt_calls.clear()

            def _stt_connect_down(*_a: object, **kwargs: object) -> _SttResp:
                _stt_calls.append(kwargs.get("timeout"))
                raise _rq_stt.exceptions.ConnectTimeout("connect")

            with _stt_patch("requests.post", side_effect=_stt_connect_down):
                try:
                    _ai_clips_mod._groq_transcribe(_stt_path)
                    raise AssertionError("connect timeout must raise GroqUnavailable")
                except _GroqUnavailable as exc:
                    assert str(exc) == "network"
            assert len(_stt_calls) == 2

            _stt_calls.clear()

            def _stt_read_timeout(*_a: object, **kwargs: object) -> _SttResp:
                _stt_calls.append(kwargs.get("timeout"))
                raise _rq_stt.exceptions.ReadTimeout("read")

            with _stt_patch("requests.post", side_effect=_stt_read_timeout):
                try:
                    _ai_clips_mod._groq_transcribe(_stt_path)
                    raise AssertionError("read timeout must raise GroqUnavailable")
                except _GroqUnavailable as exc:
                    assert str(exc) == "network"
            assert len(_stt_calls) == 1
    finally:
        if _prev_groq is None:
            _os.environ.pop("GROQ_API_KEY", None)
        else:
            _os.environ["GROQ_API_KEY"] = _prev_groq

    with _stt_tempfile.NamedTemporaryFile(suffix=".mp3") as _route_fh:
        _route_path = Path(_route_fh.name)
        _route_fh.write(b"ID3route")
        _route_fh.flush()
        _route_calls: list[str] = []

        def _route_sidecar(path: str, audio_path: Path, *, timeout: float) -> dict:
            _route_calls.append(path)
            if path == "/lid":
                return {"lang": "ru", "prob": 0.93, "speech": True}
            return {"text": "привет клип"}

        with _stt_patch.object(_ai_clips_mod, "local_asr_ready", return_value=True):
            with _stt_patch.object(
                _ai_clips_mod, "_sidecar_post", side_effect=_route_sidecar
            ):
                with _stt_patch.object(
                    _ai_clips_mod, "_groq_transcribe", return_value="whisper"
                ) as _groq_asr:
                    assert (
                        _ai_clips_mod._transcribe_audio_window(_route_path)
                        == "привет клип"
                    )
                    assert _route_calls == ["/lid", "/transcribe"]
                    _groq_asr.assert_not_called()

        _route_calls.clear()

        def _route_uk(path: str, audio_path: Path, *, timeout: float) -> dict:
            _route_calls.append(path)
            return {"lang": "uk", "prob": 0.95, "speech": True}

        _prev_groq = _os.environ.get("GROQ_API_KEY")
        _os.environ["GROQ_API_KEY"] = "self_check_route_uk"
        _ai_clips_mod._groq_rate_limited_at = None
        _ai_clips_mod._groq_stt_rate_limited_at = None
        try:
            with _stt_patch.object(
                _ai_clips_mod, "local_asr_ready", return_value=True
            ):
                with _stt_patch.object(
                    _ai_clips_mod, "_sidecar_post", side_effect=_route_uk
                ):
                    with _stt_patch.object(
                        _ai_clips_mod, "ai_clips_ready", return_value=True
                    ):
                        with _stt_patch.object(
                            _ai_clips_mod,
                            "_groq_transcribe",
                            return_value="uk whisper",
                        ) as _groq_uk:
                            assert (
                                _ai_clips_mod._transcribe_audio_window(
                                    _route_path
                                )
                                == "uk whisper"
                            )
                            _groq_uk.assert_called_once()
            assert _route_calls == ["/lid"]
        finally:
            if _prev_groq is None:
                _os.environ.pop("GROQ_API_KEY", None)
            else:
                _os.environ["GROQ_API_KEY"] = _prev_groq

    from ai_subscription_intent import (
        IntentNeedLogin,
        IntentReject,
        SubscriptionIntent,
        extract_subscription_intent,
        looks_like_ai_clips_request,
        merge_login_intent,
        parse_intent_payload,
        try_bare_channel_intent,
    )

    ok = parse_intent_payload(
        '{"ok":true,"alert_type":"live","twitch_login":"xQc","dest":"dm",'
        '"message_template":null,"advanced_requested":["delay"]}'
    )
    assert isinstance(ok, SubscriptionIntent)
    assert ok.twitch_login == "xqc"
    assert ok.alert_type == "live"
    assert ok.advanced_requested == ["delay"]
    reject = parse_intent_payload(
        '{"ok":false,"reason":"not_subscription"}'
    )
    assert isinstance(reject, IntentReject)
    assert reject.reason == "not_subscription"
    # Model prose / non-JSON must not become a chat reply path.
    assert isinstance(parse_intent_payload("Sure! Here's how…"), IntentReject)
    assert isinstance(
        parse_intent_payload(
            '{"ok":true,"alert_type":"drops","twitch_login":"xqc"}'
        ),
        IntentReject,
    )
    bare = try_bare_channel_intent("xqcow")
    assert isinstance(bare, SubscriptionIntent)
    assert bare.twitch_login == "xqcow" and bare.alert_type == "live"
    assert try_bare_channel_intent("@Shroud").twitch_login == "shroud"
    assert (
        try_bare_channel_intent("https://www.twitch.tv/shroud").twitch_login
        == "shroud"
    )
    assert try_bare_channel_intent("алерт когда xQc в эфире") is None
    assert try_bare_channel_intent("https://www.twitch.tv/team/livecoders") is None
    need = parse_intent_payload(
        '{"ok":false,"reason":"need_login","alert_type":"live",'
        '"message_template":"🔴<ник> ведёт трансляцию\\n{name}\\n🎮{game}"}',
        prompt_text="с аватаром профиля",
    )
    assert isinstance(need, IntentNeedLogin)
    assert need.message_template.startswith("🔴{username}")
    assert need.cover_requested
    missing_login = parse_intent_payload(
        '{"ok":true,"alert_type":"live","twitch_login":"","dest":"dm",'
        '"message_template":"коротко: {username} в эфире"}'
    )
    assert isinstance(missing_login, IntentNeedLogin)
    clips = parse_intent_payload('{"ok":false,"reason":"ai_clips"}')
    assert isinstance(clips, IntentReject) and clips.reason == "ai_clips"
    assert looks_like_ai_clips_request("Нарезку интересных моментов")
    assert isinstance(
        extract_subscription_intent("Нарезку интересных моментов"), IntentReject
    )
    vague = extract_subscription_intent("Давай")
    assert isinstance(vague, IntentNeedLogin)
    merged = merge_login_intent(
        try_bare_channel_intent("okiaura"),
        IntentNeedLogin(
            message_template="🔴{username} ведёт трансляцию",
            cover_requested=True,
        ),
    )
    assert merged.twitch_login == "okiaura"
    assert merged.message_template == "🔴{username} ведёт трансляцию"

    # Durable AI clips job row survives restart (queued → resumable).
    import tempfile as _tempfile

    with _tempfile.TemporaryDirectory() as tmp:
        from db import SqliteDatabase

        jdb = SqliteDatabase(Path(tmp) / "ai_clips_jobs.db")
        jid = jdb.create_ai_clips_job(7, vod_id="99", vod_title="t")
        assert jid is not None and jid > 0
        assert jdb.count_active_ai_clips_jobs() == 1
        assert jdb.create_ai_clips_job(7, vod_id="99", vod_title="again") is None
        assert jdb.count_active_ai_clips_jobs() == 1
        jid2 = jdb.create_ai_clips_job(7, vod_id="100", vod_title="t2")
        assert jid2 is not None and jid2 != jid
        listed = jdb.list_active_ai_clips_jobs(7)
        assert [j.vod_id for j in listed] == ["99", "100"]
        same = jdb.get_active_ai_clips_job_for_vod(7, vod_id="99")
        assert same is not None and same.id == jid
        jdb.update_ai_clips_job(jid, status="analyzing", peaks_json="[]", progress_pct=42)
        assert len(jdb.list_resumable_ai_clips_jobs()) == 2
        active = jdb.get_active_ai_clips_job(7)
        assert active is not None and active.vod_id == "100"
        jdb.update_ai_clips_job(jid, status="done", progress_pct=100)
        jdb.update_ai_clips_job(jid2, status="done", progress_pct=100)
        assert jdb.count_active_ai_clips_jobs() == 0
        assert jdb.get_active_ai_clips_job(7) is None
        assert jdb.list_active_ai_clips_jobs(7) == []
        assert jdb.get_done_ai_clips_job(7, vod_id="99") is not None
        assert jdb.get_done_ai_clips_job(7, vod_id="nope") is None
        jid3 = jdb.create_ai_clips_job(7, vod_id="99", vod_title="rerun")
        assert jid3 is not None and jid3 != jid
        jdb.update_ai_clips_job(jid3, status="done", progress_pct=100)

        jdb.set_ai_clips_auto_enabled(
            7, enabled=True, twitch_user_id="42", last_vod_id="99"
        )
        pref = jdb.get_ai_clips_auto(7)
        assert pref is not None and pref.enabled and pref.last_vod_id == "99"
        assert len(jdb.list_enabled_ai_clips_auto()) == 1
        jdb.update_ai_clips_auto_last_vod(7, last_vod_id="100")
        assert jdb.get_ai_clips_auto(7).last_vod_id == "100"
        jdb.set_ai_clips_auto_enabled(7, enabled=False)
        assert jdb.get_ai_clips_auto(7).enabled is False
        assert jdb.list_enabled_ai_clips_auto() == []

        ctok = "b" * 24
        cid = jdb.create_clip_compilation_job(7, period="7d", token=ctok)
        assert cid > 0
        assert jdb.get_active_clip_compilation_job(7) is not None
        jdb.update_clip_compilation_job(
            cid,
            status="done",
            path="/tmp/x.mp4",
            progress_pct=100,
            expires_at="2000-01-01T00:00:00Z",
        )
        assert jdb.get_clip_compilation_by_token(ctok) is not None
        assert len(jdb.list_expired_clip_compilation_jobs()) >= 1
        jdb.delete_clip_compilation_job(cid)
        assert jdb.get_clip_compilation_by_token(ctok) is None

    ops_py = Path(__file__).resolve().parents[1] / "scripts" / "posthog-ops-event.py"
    assert ops_py.is_file()
    op = subprocess.run(
        [
            sys.executable,
            str(ops_py),
            "--job",
            "self_check",
            "--status",
            "ok",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert op.returncode == 0, op.stderr

    class _Stats:
        users = 1
        notify_users = 1
        unique_owners = 1
        subscriptions_total = 2
        subscriptions_enabled = 1
        subscriptions_disabled = 1
        unique_twitch_channels = 1
        premium_paid = 0
        blocked_users = 0
        sys_updates = 1
        sys_availability = 1
        sys_other = 1
        sys_promo = 1
        locale_en = 0
        locale_ru = 1
        locale_uk = 0
        locale_it = 0
        locale_es = 0
        locale_unset = 0
        max_users = 3
        max_destinations_enabled = 2
        max_channel_subscribers = 10

    analytics_mod.capture_bot_stats(_Stats())

    # A rejected-credential exception must export to PostHog logs with no secret.
    analytics_mod._redaction_self_check()

    from bot import _seconds_until_next_daily_stats

    delay = _seconds_until_next_daily_stats()
    assert 0 < delay <= 24 * 3600

    CHANNEL = "marfapr"
    t = TwitchClient()
    # 429 backoff: Retry-After respected once, then success.
    import time

    from unittest.mock import MagicMock, patch
    from twitch import _install_rate_limit_backoff, _retry_after_seconds

    fake429 = MagicMock()
    fake429.status_code = 429
    fake429.headers = {"Retry-After": "0"}
    fake200 = MagicMock()
    fake200.status_code = 200
    fake200.headers = {}
    assert _retry_after_seconds(fake429, 0) == 0.5
    sess = MagicMock()
    calls = {"n": 0}

    def _orig(method, url, **kwargs):
        calls["n"] += 1
        return fake429 if calls["n"] == 1 else fake200

    sess.request = _orig
    _install_rate_limit_backoff(sess)
    with patch("twitch.time.sleep") as sleep_mock:
        out = sess.request("GET", "https://api.twitch.tv/helix/users")
    assert out.status_code == 200 and calls["n"] == 2
    sleep_mock.assert_called_once()

    # Transient ReadTimeout: retry once, then success (Helix/Fastly blip).
    import requests as _requests

    to_calls = {"n": 0}

    def _orig_timeout(method, url, **kwargs):
        to_calls["n"] += 1
        if to_calls["n"] == 1:
            raise _requests.exceptions.ReadTimeout("read timed out")
        return fake200

    sess_to = MagicMock()
    sess_to.request = _orig_timeout
    _install_rate_limit_backoff(sess_to)
    with patch("twitch.time.sleep") as sleep_to:
        out = sess_to.request("GET", "https://api.twitch.tv/helix/streams")
    assert out.status_code == 200 and to_calls["n"] == 2
    sleep_to.assert_called_once()

    # Exhausted ReadTimeout retries: re-raise after max attempts.
    def _always_timeout(method, url, **kwargs):
        raise _requests.exceptions.ReadTimeout("read timed out")

    sess_fail = MagicMock()
    sess_fail.request = _always_timeout
    _install_rate_limit_backoff(sess_fail)
    with patch("twitch.time.sleep"):
        try:
            sess_fail.request("GET", "https://api.twitch.tv/helix/streams")
            raise AssertionError("expected ReadTimeout")
        except _requests.exceptions.ReadTimeout:
            pass

    # Helix 5xx on GET: retry, then success; on POST: no retry.
    fake500 = MagicMock()
    fake500.status_code = 500
    fake500.headers = {}
    s5_calls: list = []

    def _orig500(method, url, **kwargs):
        s5_calls.append(method)
        return fake500 if len(s5_calls) == 1 else fake200

    sess500 = MagicMock()
    sess500.request = _orig500
    _install_rate_limit_backoff(sess500)
    with patch("twitch.time.sleep") as sleep_500:
        out = sess500.request("GET", "https://api.twitch.tv/helix/schedule")
    assert out.status_code == 200 and len(s5_calls) == 2
    sleep_500.assert_called_once()
    s5_calls.clear()
    with patch("twitch.time.sleep") as sleep_post:
        out = sess500.request("POST", "https://api.twitch.tv/helix/schedule/segment")
    assert out.status_code == 500 and len(s5_calls) == 1
    sleep_post.assert_not_called()

    # A poll deadline that already passed fails before any attempt runs.
    dl_calls = {"n": 0}

    def _deadline_timeout(method, url, **kwargs):
        dl_calls["n"] += 1
        # The wrapper pops _deadline, so requests never sees the private kwarg.
        assert "_deadline" not in kwargs
        raise _requests.exceptions.ReadTimeout("read timed out")

    sess_dl = MagicMock()
    sess_dl.request = _deadline_timeout
    _install_rate_limit_backoff(sess_dl)
    with patch("twitch.time.sleep") as sleep_dl:
        try:
            sess_dl.request(
                "GET",
                "https://api.twitch.tv/helix/streams",
                timeout=5,
                _deadline=time.monotonic() - 1,
            )
            raise AssertionError("expected Timeout at the passed poll deadline")
        except _requests.exceptions.Timeout:
            pass
    assert dl_calls["n"] == 0
    sleep_dl.assert_not_called()

    # An attempt's timeout is capped at the time left, and no wait may end
    # past the deadline.
    dl_timeouts: list = []

    def _deadline_timeout_short(method, url, **kwargs):
        dl_timeouts.append(kwargs["timeout"])
        raise _requests.exceptions.ReadTimeout("read timed out")

    sess_dl2 = MagicMock()
    sess_dl2.request = _deadline_timeout_short
    _install_rate_limit_backoff(sess_dl2)
    with patch("twitch.time.sleep") as sleep_dl2:
        try:
            sess_dl2.request(
                "GET",
                "https://api.twitch.tv/helix/streams",
                timeout=15,
                _deadline=time.monotonic() + 2,
            )
            raise AssertionError("expected ReadTimeout inside the poll budget")
        except _requests.exceptions.ReadTimeout:
            pass
    assert all(t <= 2.0 for t in dl_timeouts), dl_timeouts
    slept = sum(call.args[0] for call in sleep_dl2.call_args_list)
    assert slept < 2.0, slept

    # A 429 whose Retry-After does not fit the budget gives up at once.
    fake429_long = MagicMock()
    fake429_long.status_code = 429
    fake429_long.headers = {"Retry-After": "60"}
    sess_dl429 = MagicMock()
    sess_dl429.request = lambda method, url, **kwargs: fake429_long
    _install_rate_limit_backoff(sess_dl429)
    with patch("twitch.time.sleep") as sleep_dl429:
        out = sess_dl429.request(
            "GET",
            "https://api.twitch.tv/helix/streams",
            timeout=15,
            _deadline=time.monotonic() + 30,
        )
    assert out.status_code == 429
    sleep_dl429.assert_not_called()

    # check_streams bounds the Helix poll so the tick fits CHECK_INTERVAL:
    # an exhausted budget raises instead of returning partial live state.
    budget_client = TwitchClient()
    budget_client._headers = lambda: {}  # type: ignore[method-assign]
    stream_calls: list = []

    def _streams_get(url, **kwargs):
        stream_calls.append(kwargs)
        resp = MagicMock()
        resp.json.return_value = {"data": [{"user_id": "1"}]}
        return resp

    budget_client._session.get = _streams_get  # type: ignore[method-assign]
    try:
        budget_client.get_live_streams(["1", "2"], budget_sec=0)
        raise AssertionError("expected Timeout when the poll budget is spent")
    except _requests.exceptions.Timeout:
        pass
    assert stream_calls == []
    assert budget_client.get_live_streams(["1"], budget_sec=30) == {
        "1": {"user_id": "1"}
    }
    assert stream_calls[0]["_deadline"] is not None
    assert stream_calls[0]["timeout"] == 15
    assert budget_client.get_live_streams(["1"]) == {"1": {"user_id": "1"}}
    assert stream_calls[-1]["_deadline"] is None
    stream_calls.clear()
    budget_client.get_live_streams([str(i) for i in range(250)], budget_sec=30)
    assert len(stream_calls) == 3

    # 401 rejected token: refresh headers once, then retry succeeds.
    fake401 = MagicMock()
    fake401.status_code = 401
    fake401.headers = {}
    seen_headers: list = []

    def _orig401(method, url, **kwargs):
        seen_headers.append((kwargs.get("headers") or {}).get("Authorization"))
        return fake401 if len(seen_headers) == 1 else fake200

    sess401 = MagicMock()
    sess401.request = _orig401

    def _on_unauthorized(headers):
        return {**(headers or {}), "Authorization": "Bearer fresh"}

    _install_rate_limit_backoff(sess401, _on_unauthorized)
    out = sess401.request(
        "GET",
        "https://api.twitch.tv/helix/users",
        headers={"Authorization": "Bearer stale"},
    )
    assert out.status_code == 200 and len(seen_headers) == 2
    assert seen_headers == ["Bearer stale", "Bearer fresh"]

    # _refresh_app_token_headers only touches our own cached app token.
    client = TwitchClient()
    client._token = "cached"
    client._ensure_token = lambda: "renewed"  # type: ignore[method-assign]
    refreshed = client._refresh_app_token_headers(
        {"Authorization": "Bearer cached", "Client-ID": "id"}
    )
    assert refreshed == {"Authorization": "Bearer renewed", "Client-ID": "id"}
    assert client._token == ""  # cleared so _ensure_token re-fetches
    client._token = "cached"
    assert client._refresh_app_token_headers({"Authorization": "Bearer other"}) is None
    assert client._refresh_app_token_headers(None) is None
    from bot_helpers import oauth_legal_suffix, with_oauth_legal
    from health import _privacy_page
    from i18n import t as i18n_t

    assert "not affiliated" in i18n_t("twitch_not_affiliated", "en").lower()
    assert "аффилирован" in i18n_t("twitch_not_affiliated", "ru")
    assert "encrypted" in i18n_t("oauth_privacy_notice", "en").lower()
    legal = oauth_legal_suffix("en")
    assert "not affiliated" in legal.lower()
    assert "\n\n" in legal
    notice = i18n_t("oauth_privacy_notice", "en")
    affiliated = i18n_t("twitch_not_affiliated", "en")
    assert f"{notice}\n\n{affiliated}" in legal
    assert with_oauth_legal("Auth now.", "en").startswith("Auth now.")
    privacy_html = _privacy_page("en")
    assert b"Privacy" in privacy_html or b"privacy" in privacy_html.lower()
    assert "Developer Services Agreement".encode() in privacy_html
    assert b"KnockAds" in privacy_html
    assert b"sw-doc" in privacy_html and b"/site/css/stillwater.css" in privacy_html
    from health import _advanced_page
    from i18n import advanced_options_prompt_html, reload_strings

    reload_strings()
    advanced_html = _advanced_page("ru")
    assert "Продвинутые настройки оповещений".encode() in advanced_html
    assert "Обновление оповещения".encode() in advanced_html
    assert b"canonical" in advanced_html and b"/advanced" in advanced_html
    with patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"):
        prompt_html = advanced_options_prompt_html("ru")
    assert "Полное описание возможностей" in prompt_html
    assert 'href="https://twitchbot.games/advanced?lang=ru"' in prompt_html
    from scripts.classify_deploy_paths import classify_deploy_paths

    assert classify_deploy_paths([]) == "noop"
    assert classify_deploy_paths(["assets/blog/x.png", "README.md"]) == "site"
    assert classify_deploy_paths(["web_site.py", "assets/blog/x.png"]) == "full"
    assert t.parse_username(CHANNEL) == CHANNEL
    assert t.parse_username("https://www.twitch.tv/marfapr") == CHANNEL
    assert t.parse_username("https://twitch.tv/Marfapr") == CHANNEL
    assert t.parse_username("https://m.twitch.tv/marfapr") == CHANNEL
    assert t.parse_username("@marfapr") == CHANNEL
    assert t.parse_username("not valid!!!") is None
    from twitch import twitch_login_link_html, twitch_profile_url

    assert twitch_profile_url("@MarfaPR") == "https://www.twitch.tv/MarfaPR"
    assert twitch_profile_url("") == ""
    assert twitch_login_link_html("@alice") == (
        '<a href="https://www.twitch.tv/alice">alice</a>'
    )
    assert twitch_login_link_html("") == ""
    assert t.is_twitch_url("https://www.twitch.tv/marfapr")
    assert t.is_twitch_url("https://m.twitch.tv/marfapr")
    assert t.is_twitch_url("twitch.tv/marfapr")
    assert t.is_twitch_url("see https://twitch.tv/marfapr now")
    assert not t.is_twitch_url("marfapr")
    assert not t.is_twitch_url("@marfapr")
    assert t.is_standalone_twitch_url("https://www.twitch.tv/marfapr")
    assert t.is_standalone_twitch_url("https://twitch.tv/marfapr/")
    assert t.is_standalone_twitch_url("twitch.tv/marfapr")
    assert not t.is_standalone_twitch_url("Live https://twitch.tv/marfapr")
    assert not t.is_standalone_twitch_url("{username} https://twitch.tv/marfapr")
    assert not t.is_standalone_twitch_url("marfapr")
    # Synthetic category-watch / drops ids must not hit Helix /videos (400).
    assert t.get_videos_by_user("cw:999001002:1e3af59a") == []
    assert t.get_videos_by_user("drops:1:abcd") == []
    assert t.get_videos_by_user("") == []

    out = render_template("{username}: {game} / {name}", CHANNEL, "Just Chatting", "Test")
    assert out == "marfapr: Just Chatting / Test"
    assert (
        render_template("{url}", CHANNEL)
        == "https://www.twitch.tv/marfapr"
    )
    assert (
        render_template("{url}", "", stream={"user_login": "shroud"})
        == "https://www.twitch.tv/shroud"
    )
    # Monospace around placeholders/links is dropped (placeholders page paste +
    # non-clickable monospace links). Whole-template <code> from the wizard
    # example is peeled. Plain monospace without placeholders/links stays.
    assert strip_code_around_links("<code>{url}</code>") == "{url}"
    assert (
        strip_code_around_links("<code>{username} в эфире: {url}</code>")
        == "{username} в эфире: {url}"
    )
    assert (
        strip_code_around_links("<pre><code>{username}\n{url}</code></pre>")
        == "{username}\n{url}"
    )
    assert strip_code_around_links("<code>https://twitch.tv/foo</code>") == (
        "https://twitch.tv/foo"
    )
    assert (
        strip_code_around_links("<code>{game}</code> live <code>{url}</code>")
        == "{game} live {url}"
    )
    # Whole template = one code block (wizard example copy-paste).
    assert (
        strip_code_around_links(
            "<code>{username} в эфире с игрой {game}. {name}</code>"
        )
        == "{username} в эфире с игрой {game}. {name}"
    )
    assert (
        strip_code_around_links(
            "<code>{username} в эфире с игрой {game}. {name}</code>\n{url}"
        )
        == "{username} в эфире с игрой {game}. {name}\n{url}"
    )
    assert strip_code_around_links("<code>{game}</code>") == "{game}"
    # Any code span that still holds a placeholder is unwrapped (incl. spaces).
    assert (
        strip_code_around_links(
            "<code>{username} стримит, </code>бегом смотреть <code> {name}</code>"
        )
        == "{username} стримит, бегом смотреть  {name}"
    )
    # Intentional monospace without placeholders/links is kept.
    assert (
        strip_code_around_links("статус: <code>live</code> / {game}")
        == "статус: <code>live</code> / {game}"
    )
    rendered_link = render_template(
        "<code>{username} в эфире: {url}</code>", CHANNEL
    )
    assert "<code>" not in rendered_link
    assert "https://www.twitch.tv/marfapr" in rendered_link
    # Existing stored templates: strip runs at render time (no DB rewrite).
    rendered_game = render_template(
        "{username}: <code>{game}</code> — {name}", CHANNEL, "Just Chatting", "Hi"
    )
    assert rendered_game == "marfapr: Just Chatting — Hi"

    class _FakeTwitch:
        def get_user(self, login: str):
            return {"login": login} if login.lower() == "shroud" else None

    from twitch import (
        box_art_cdn_url,
        format_box_art_url,
        format_stream_thumbnail_url,
        custom_animation_image_id,
        is_ai_game_cover_image,
        is_custom_animation_image,
        is_dynamic_alert_image,
        is_game_cover_image,
        telegram_media_file_id,
        is_stream_preview_image,
        is_stream_video_preview_image,
        is_stream_file_video_preview_image,
        is_stream_capture_preview_image,
        resolve_sub_image_photo,
        strip_name_mentions_and_commands,
        template_has_game_placeholder,
        game_cover_fallback_photo_bytes,
        AI_GAME_COVER_IMAGE_ID,
        GAME_COVER_FALLBACK_PATH,
        GAME_COVER_IMAGE_ID,
        STREAM_PREVIEW_IMAGE_ID,
        STREAM_VIDEO_PREVIEW_IMAGE_ID,
        STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID,
    )

    assert GAME_COVER_FALLBACK_PATH.is_file()
    assert is_game_cover_image(GAME_COVER_IMAGE_ID)
    assert not is_game_cover_image("AgAC_test")
    assert is_ai_game_cover_image(AI_GAME_COVER_IMAGE_ID)
    assert not is_ai_game_cover_image(GAME_COVER_IMAGE_ID)
    assert is_stream_preview_image(STREAM_PREVIEW_IMAGE_ID)
    assert is_stream_video_preview_image(STREAM_VIDEO_PREVIEW_IMAGE_ID)
    assert is_stream_file_video_preview_image(STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID)
    assert is_stream_capture_preview_image(STREAM_VIDEO_PREVIEW_IMAGE_ID)
    assert is_stream_capture_preview_image(STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID)
    assert is_dynamic_alert_image(STREAM_PREVIEW_IMAGE_ID)
    assert is_dynamic_alert_image(STREAM_VIDEO_PREVIEW_IMAGE_ID)
    assert is_dynamic_alert_image(STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID)
    assert is_dynamic_alert_image(GAME_COVER_IMAGE_ID)
    assert is_dynamic_alert_image(AI_GAME_COVER_IMAGE_ID)
    assert not is_dynamic_alert_image("AgAC_test")
    gif_id = custom_animation_image_id("CgAC_gif")
    assert is_custom_animation_image(gif_id)
    assert not is_custom_animation_image("AgAC_test")
    assert not is_dynamic_alert_image(gif_id)
    assert telegram_media_file_id(gif_id) == "CgAC_gif"
    assert telegram_media_file_id("AgAC_test") == "AgAC_test"
    assert template_has_game_placeholder("{username} {game}")
    assert template_has_game_placeholder("{game_igdb}")
    assert template_has_game_placeholder("{game_steam}")
    assert not template_has_game_placeholder("{username} only")
    from i18n import image_ask_keyboard, image_edit_keyboard
    from i18n import t as i18n_image_t
    from stream_capture import (
        forget_and_unlink,
        invalidate_shared,
        peek_shared_preview,
        placeholder_preview_ready,
        preview_dir,
        purge_for_streamer,
        purge_stale_on_startup,
        register_pending,
        video_preview_ready,
    )
    from handlers.stream_preview import mark_preview_refresh

    assert "обложк" in i18n_image_t("image_add", "ru").lower()
    assert "cover" in i18n_image_t("image_add", "en").lower()
    ask_kb = image_ask_keyboard("ru", game_cover_on=False, stream_preview_on=False)
    ask_labels = [b.text for row in ask_kb.inline_keyboard for b in row]
    assert any("превью" in lab.lower() for lab in ask_labels)
    assert any("gif" in lab.lower() for lab in ask_labels)
    assert any("видео" in lab.lower() for lab in ask_labels)
    assert any(lab.startswith("⬜️ ") and "обложк" in lab.lower() for lab in ask_labels)
    assert any("ии" in lab.lower() for lab in ask_labels)
    assert any(
        b.callback_data == "image_ask:ai_image"
        for row in ask_kb.inline_keyboard
        for b in row
    )
    assert any("сво" in lab.lower() for lab in ask_labels)
    assert any(lab == "Далее" for lab in ask_labels)
    assert not any("пропуст" in lab.lower() for lab in ask_labels)
    assert any(
        b.callback_data == "image_ask:next"
        for row in ask_kb.inline_keyboard
        for b in row
    )
    from bothub import build_stream_cover_prompt

    prompt = build_stream_cover_prompt(
        game_name="Hades",
        game_description="Battle out of hell.",
    )
    assert "Hades" in prompt
    assert "Battle out of hell" in prompt
    assert "no text" in prompt.lower() or "zero readable text" in prompt.lower()
    assert "livestream" in prompt.lower() or "streaming" in prompt.lower()
    assert "DEMO" in prompt  # explicit ban list for Lite
    # Category-stable: no streamer in prompt (covers cached per game_id).
    assert "marfapr" not in prompt.lower()
    from bothub import (
        BotHubInsufficientCapsError,
        bothub_image_models,
        generate_alert_cover_bytes,
        is_bothub_insufficient_caps,
        preferred_image_model,
    )
    from config import BOTHUB_IMAGE_MODEL, BOTHUB_IMAGE_MODEL_FALLBACK

    assert is_bothub_insufficient_caps(
        403, '{"error":{"code":"NOT_ENOUGH_TOKENS","message":"Недостаточно CAPS"}}'
    )
    assert not is_bothub_insufficient_caps(403, '{"error":{"code":"OTHER"}}')
    assert not is_bothub_insufficient_caps(500, "NOT_ENOUGH_TOKENS")
    assert issubclass(BotHubInsufficientCapsError, RuntimeError)
    assert bothub_image_models()[0] == BOTHUB_IMAGE_MODEL
    if BOTHUB_IMAGE_MODEL_FALLBACK and BOTHUB_IMAGE_MODEL_FALLBACK != BOTHUB_IMAGE_MODEL:
        assert BOTHUB_IMAGE_MODEL_FALLBACK in bothub_image_models()
    import tempfile
    from db.sqlite import SqliteDatabase
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        adb = SqliteDatabase(Path(tmp) / "ai_cover.db")
        fake = b"\x89PNG\r\n\x1a\n" + b"x" * 300
        calls = {"n": 0}

        def _fake_gen(_prompt: str) -> bytes:
            calls["n"] += 1
            return fake

        with patch("bothub.bothub_configured", return_value=True), patch(
            "bothub.generate_cover_image", side_effect=_fake_gen
        ), patch("bothub.BOTHUB_IMAGE_MODEL", "test-model"), patch(
            "bothub.BOTHUB_IMAGE_MODEL_FALLBACK", ""
        ):
            first = generate_alert_cover_bytes(
                stream={"game_id": "509658", "game_name": "Just Chatting"},
                twitch=None,
                db=adb,
            )
            second = generate_alert_cover_bytes(
                stream={"game_id": "509658", "game_name": "Just Chatting"},
                twitch=None,
                db=adb,
            )
        assert first == fake and second == fake
        assert calls["n"] == 1
        cached = adb.get_ai_game_cover("509658")
        assert cached and cached["image_bytes"] == fake
        assert cached["model"] == "test-model"

    import bothub as bothub_mod

    bothub_mod._bothub_caps_fallback_run = False
    with patch("bothub.BOTHUB_API_KEY", "test-key"), patch(
        "bothub.BOTHUB_IMAGE_MODEL", "primary-model"
    ), patch("bothub.BOTHUB_IMAGE_MODEL_FALLBACK", ""), patch(
        "bothub._http"
    ) as http_mock, patch("bothub._report_insufficient_caps") as report_caps:
        caps_body = '{"error":{"code":"NOT_ENOUGH_TOKENS","message":"Недостаточно CAPS"}}'
        resp = type("R", (), {})()
        resp.ok = False
        resp.status_code = 403
        resp.text = caps_body
        http_mock.post.return_value = resp
        from bothub import generate_cover_image

        try:
            generate_cover_image("test prompt")
            raise AssertionError("expected BotHubInsufficientCapsError")
        except BotHubInsufficientCapsError as exc:
            assert "CAPS insufficient" in str(exc)
            report_caps.assert_called_once()
            assert report_caps.call_args[0][0] is exc
    bothub_mod._bothub_caps_fallback_run = False

    # Primary CAPS → sticky fallback model succeeds; later calls skip primary.
    with patch("bothub.BOTHUB_API_KEY", "test-key"), patch(
        "bothub.BOTHUB_IMAGE_MODEL", "primary-model"
    ), patch("bothub.BOTHUB_IMAGE_MODEL_FALLBACK", "fallback-model"), patch(
        "bothub._http"
    ) as http_mock:
        caps_body = '{"error":{"code":"NOT_ENOUGH_TOKENS","message":"Недостаточно CAPS"}}'
        caps_resp = type("R", (), {})()
        caps_resp.ok = False
        caps_resp.status_code = 403
        caps_resp.text = caps_body
        ok_resp = type("R", (), {})()
        ok_resp.ok = True
        ok_resp.status_code = 200
        ok_resp.json = lambda: {
            "data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"y" * 300).decode()}]
        }
        http_mock.post.side_effect = [caps_resp, ok_resp]
        from bothub import generate_cover_image

        raw = generate_cover_image("test prompt")
        assert raw.startswith(b"\x89PNG")
        assert bothub_mod._bothub_caps_fallback_run is True
        assert bothub_image_models() == ["fallback-model"]
        assert preferred_image_model() == "fallback-model"
        # Second call uses fallback only (no primary attempt).
        http_mock.post.side_effect = [ok_resp]
        generate_cover_image("again")
        assert http_mock.post.call_count == 3
        assert http_mock.post.call_args_list[2][1]["json"]["model"] == "fallback-model"
    bothub_mod._bothub_caps_fallback_run = False
    on_kb = image_ask_keyboard("ru", game_cover_on=True, stream_preview_on=False)
    on_labels = [b.text for row in on_kb.inline_keyboard for b in row]
    assert any(lab.startswith("✅ ") and "обложк" in lab.lower() for lab in on_labels)
    preview_kb = image_ask_keyboard("ru", stream_preview_on=True)
    preview_labels = [b.text for row in preview_kb.inline_keyboard for b in row]
    assert any(
        lab.startswith("✅ ")
        and "превью" in lab.lower()
        and "gif" not in lab.lower()
        and "видео" not in lab.lower()
        for lab in preview_labels
    )
    video_kb = image_ask_keyboard("ru", stream_video_preview_on=True)
    video_labels = [b.text for row in video_kb.inline_keyboard for b in row]
    assert any(lab.startswith("✅ ") and "gif" in lab.lower() for lab in video_labels)
    file_kb = image_ask_keyboard("ru", stream_file_video_preview_on=True)
    file_labels = [b.text for row in file_kb.inline_keyboard for b in row]
    assert any(lab.startswith("✅ ") and "видео" in lab.lower() for lab in file_labels)
    edit_kb = image_edit_keyboard(
        "ru", has_image=True, game_cover_on=True, stream_preview_on=False
    )
    edit_labels = [b.text for row in edit_kb.inline_keyboard for b in row]
    assert any(lab.startswith("✅ ") and "обложк" in lab.lower() for lab in edit_labels)
    assert any("превью" in lab.lower() for lab in edit_labels)
    assert format_box_art_url(
        "https://cdn.example/{width}x{height}.jpg", width=1920, height=2560
    ) == "https://cdn.example/1920x2560.jpg"
    assert (
        format_stream_thumbnail_url(
            "https://static-cdn.jtvnw.net/previews-ttv/live_user_x-{width}x{height}.jpg"
        )
        == "https://static-cdn.jtvnw.net/previews-ttv/live_user_x-1280x720.jpg"
    )
    # Helix VOD thumbs use %{width}x%{height} — must not leave a leading %.
    assert (
        format_stream_thumbnail_url(
            "https://static-cdn.jtvnw.net/cf_vods/x/thumb/thumb0-%{width}x%{height}.jpg"
        )
        == "https://static-cdn.jtvnw.net/cf_vods/x/thumb/thumb0-1280x720.jpg"
    )
    # Kick rejects query strings (HTTP 400): literal snapshot URLs stay intact.
    assert (
        format_stream_thumbnail_url(
            "https://web.kick.com/api/v1/channels/123/thumbnail.jpeg",
            cache_bust=True,
        )
        == "https://web.kick.com/api/v1/channels/123/thumbnail.jpeg"
    )
    assert isinstance(video_preview_ready(), bool)
    assert isinstance(placeholder_preview_ready(), bool)
    assert preview_dir().name == "stream_preview"
    _prev = preview_dir()
    _prev.mkdir(parents=True, exist_ok=True)
    _f1 = _prev / "preview_selfcheck_a.mp4"
    _f2 = _prev / "preview_selfcheck_b.mp4"
    _f1.write_bytes(b"a")
    _f2.write_bytes(b"b")
    register_pending(_f1, "111")
    register_pending(_f2, "222")
    assert purge_for_streamer("111") == 1
    assert not _f1.exists()
    assert _f2.exists()
    forget_and_unlink(_f2)
    assert not _f2.exists()
    # Shared cache: forget keeps file until invalidate/purge.
    import stream_capture as _sc
    import time as _time

    _f_shared = _prev / "preview_selfcheck_shared.mp4"
    _f_shared.write_bytes(b"shared")
    with _sc._LOCK:
        _sc._SHARED["333"] = _sc._SharedEntry(
            path=_f_shared, data=b"shared", mono=_time.monotonic()
        )
        _sc._PENDING[str(_f_shared.resolve())] = "333"
    forget_and_unlink(_f_shared)
    assert _f_shared.exists()
    # Stream-lifetime: aged mono must still hit (no short TTL).
    with _sc._LOCK:
        e = _sc._SHARED["333"]
        _sc._SHARED["333"] = _sc._SharedEntry(
            path=e.path, data=e.data, mono=_time.monotonic() - 10_000
        )
    assert _sc._shared_get("333") is not None
    peeked = peek_shared_preview("333")
    assert peeked is not None and peeked.data == b"shared"
    assert peek_shared_preview("missing") is None
    assert not hasattr(_sc, "SHARED_TTL_SEC")
    invalidate_shared("333")
    assert not _f_shared.exists()
    _bd: dict = {}
    mark_preview_refresh(_bd, 7)
    assert float(_bd["stream_preview_refresh_at"][7]) > 0
    from handlers.stream_preview import (
        _preview_caption,
        build_preview_placeholder_mp4,
        live_streams_from_poll_snapshot,
        refresh_live_stream_previews,
        schedule_preview_upgrade,
        upgrade_placeholder_preview,
    )
    import inspect as _inspect

    # First alert: placeholder MP4 + background upgrade (not blocking ~30s capture).
    import handlers.delivery as _delivery

    _send_src = _inspect.getsource(_delivery._send_notification_inner)
    assert "build_preview_placeholder_mp4" in _send_src
    assert "peek_shared_preview" in _send_src
    assert "schedule_preview_upgrade" in _send_src
    assert "need_preview_upgrade" in _send_src
    # Offline end alerts must not start streamlink/ffmpeg after purge.
    assert 'alert_type != "end"' in _send_src
    assert callable(schedule_preview_upgrade)
    assert callable(upgrade_placeholder_preview)
    assert callable(build_preview_placeholder_mp4)
    assert build_preview_placeholder_mp4({}) is None
    assert build_preview_placeholder_mp4(None) is None
    # Quality: prefer 720p source and keep resolution in the size-trim re-encode.
    assert _sc._QUALITY.split(",")[0] == "720p"
    _renc_src = _inspect.getsource(_sc._ffmpeg_reencode_light)
    assert "fps=30" in _renc_src
    assert "scale=w='min({_ANIM_MAX_WIDTH},iw)':h=-2" in _renc_src
    assert _sc._ANIM_MAX_WIDTH == 1280
    assert "duration" in _inspect.signature(
        _sc._ffmpeg_reencode_light
    ).parameters
    assert "scale=640" not in _renc_src
    # Every 720p refresh re-encodes; a slower preset or long timeout stalls the preview job.
    assert _sc._REENCODE_PRESET in ("superfast", "ultrafast")
    assert _sc._REENCODE_TIMEOUT_SEC <= 90.0
    assert "_REENCODE_TIMEOUT_SEC" in _renc_src
    assert "_ENCODE_LOCK" in _renc_src
    # force=True refresh must join the same in-flight capture as the upgrade path.
    _cap_src = _inspect.getsource(_sc.capture_live_preview_mp4)
    assert "including force=True" in _cap_src
    assert _cap_src.count("_INFLIGHT") >= 2
    assert "if not force:\n            _finish_inflight" not in _cap_src
    _inv_src = _inspect.getsource(_sc.invalidate_shared)
    assert "_INFLIGHT" not in _inv_src

    import threading as _threading
    from unittest.mock import patch as _patch

    _uid = "selfcheck-preview-uid"
    _login = "aldonxself"
    _records = {"n": 0}
    _started = _threading.Event()

    def _fake_record(_login, path, duration=30.0):
        _records["n"] += 1
        _started.set()
        _time.sleep(0.15)
        Path(path).write_bytes(b"preview-bytes")
        return True

    with _sc._LOCK:
        _sc._SHARED.pop(_uid, None)
        _sc._INFLIGHT.pop(_uid, None)
    try:
        with _patch.object(_sc, "video_preview_ready", return_value=True), _patch.object(
            _sc, "_record_streamlink_pipe", side_effect=_fake_record
        ), _patch.object(_sc, "_record_hls_copy", return_value=False), _patch.object(
            _sc, "_mp4_looks_animated", return_value=True
        ):
            _out: list = []

            def _run(force: bool) -> None:
                _out.append(
                    _sc.capture_live_preview_mp4(
                        _login, twitch_user_id=_uid, duration=5.0, force=force
                    )
                )

            t1 = _threading.Thread(target=_run, args=(False,))
            t2 = _threading.Thread(target=_run, args=(True,))
            t1.start()
            assert _started.wait(timeout=2.0)
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
        assert _records["n"] == 1, _records
        assert len(_out) == 2 and _out[0] is not None and _out[1] is not None
        assert _out[0].data == _out[1].data == b"preview-bytes"
    finally:
        _sc.purge_for_streamer(_uid)

    _enc_now = {"n": 0, "max": 0}
    _enc_lock = _threading.Lock()

    def _fake_ffmpeg(cmd, timeout=90.0):
        dest = Path(cmd[-1])
        with _enc_lock:
            _enc_now["n"] += 1
            _enc_now["max"] = max(_enc_now["max"], _enc_now["n"])
        _time.sleep(0.1)
        dest.write_bytes(b"lite")
        with _enc_lock:
            _enc_now["n"] -= 1
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    _src_a = _prev / "preview_selfcheck_enc_a.mp4"
    _src_b = _prev / "preview_selfcheck_enc_b.mp4"
    _dst_a = _prev / "preview_selfcheck_enc_a_lite.mp4"
    _dst_b = _prev / "preview_selfcheck_enc_b_lite.mp4"
    _src_a.write_bytes(b"a")
    _src_b.write_bytes(b"b")
    try:
        with _patch.object(_sc, "_run_killable", side_effect=_fake_ffmpeg):
            ea = _threading.Thread(
                target=_sc._ffmpeg_reencode_light,
                args=(_src_a, _dst_a),
                kwargs={"duration": 5.0},
            )
            eb = _threading.Thread(
                target=_sc._ffmpeg_reencode_light,
                args=(_src_b, _dst_b),
                kwargs={"duration": 5.0},
            )
            ea.start()
            eb.start()
            ea.join(timeout=3.0)
            eb.join(timeout=3.0)
        assert _enc_now["max"] == 1, _enc_now
        assert _dst_a.is_file() and _dst_b.is_file()
    finally:
        for _p in (_src_a, _src_b, _dst_a, _dst_b):
            if _p.exists():
                _p.unlink()
    # After a refresh capture, shared cache must remain for later first-sends.
    assert _inspect.getsource(refresh_live_stream_previews).count(
        "invalidate_shared"
    ) == 1
    from handlers.background_jobs import (
        JOB_CHECK_STREAMS,
        JOB_STREAM_PREVIEWS,
        JOB_RGG_LIVE_UPDATES,
        install_scheduler_visibility,
    )
    from handlers import notifications as _notif
    from handlers import stream_preview as _sp

    # Animation metadata matches the 720p capture, not the old 640x360 hint.
    assert (_sp._ANIM_WIDTH, _sp._ANIM_HEIGHT) == (1280, 720)
    # Preview capture must not run inside the 60s check_streams tick.
    assert "refresh_live_stream_previews" not in _inspect.getsource(
        _notif.check_streams
    )
    assert "check_stream_previews" in _inspect.getsource(_sp)
    assert "stream preview %s took" in _inspect.getsource(_sp.check_stream_previews)
    assert "_preview_kind_label" in _inspect.getsource(_sp)
    assert _sp._MAX_VIDEO_CAPTURES_PER_TICK == 1
    assert _sp._preview_kind_label("__stream_preview__") == "photo"
    assert _sp._preview_kind_label("__stream_video_preview__") == "gif"
    assert _sp._preview_kind_label("__stream_file_video_preview__") == "file_video"

    async def _preview_caps_one_video_per_tick() -> None:
        """Two due video streamers → only one ffmpeg capture this tick."""
        from unittest.mock import AsyncMock, MagicMock, patch
        from types import SimpleNamespace

        from handlers.stream_preview import refresh_live_stream_previews
        from twitch import STREAM_VIDEO_PREVIEW_IMAGE_ID

        calls: list[str] = []

        def _fake_build(*, login: str, twitch_user_id: str, force: bool = False):
            calls.append(login)
            return None

        class _Db:
            def get_enabled_by_twitch_user_id(self, uid: str):
                return [
                    SimpleNamespace(
                        id=int(uid) * 10,
                        owner_id=1,
                        twitch_username=f"u{uid}",
                        last_message_id=1,
                        chat_id=1,
                        image_file_id=STREAM_VIDEO_PREVIEW_IMAGE_ID,
                    )
                ]

        live = {
            "1": {"user_login": "one", "user_name": "One"},
            "2": {"user_login": "two", "user_name": "Two"},
        }
        with (
            patch(
                "handlers.stream_preview.build_stream_video_mp4",
                side_effect=_fake_build,
            ),
            patch(
                "handlers.stream_preview.video_preview_ready",
                return_value=True,
            ),
            patch(
                "premium.has_feature_sync",
                return_value=True,
            ),
            patch(
                "handlers.stream_preview._edit_preview_media",
                new=AsyncMock(return_value=True),
            ),
        ):
            await refresh_live_stream_previews(
                MagicMock(), _Db(), MagicMock(), live, {}
            )
        assert calls == ["one"], calls

    import asyncio as _asyncio

    _asyncio.run(_preview_caps_one_video_per_tick())

    async def _preview_upgrade_edits_same_type() -> None:
        """Background upgrade captures once and editMessageMedia with shared bytes."""
        from unittest.mock import AsyncMock, MagicMock, patch
        from types import SimpleNamespace

        from handlers.stream_preview import upgrade_placeholder_preview
        from twitch import STREAM_VIDEO_PREVIEW_IMAGE_ID

        captured = SimpleNamespace(
            path=MagicMock(),
            data=b"mp4-bytes",
            twitch_user_id="9",
        )
        sub = SimpleNamespace(
            id=42,
            owner_id=1,
            last_message_id=99,
            image_file_id=STREAM_VIDEO_PREVIEW_IMAGE_ID,
            twitch_username="x",
            twitch_user_id="9",
            chat_id=-100,
        )
        from premium import PremiumStatus

        db = MagicMock()
        db.get_subscription.return_value = sub
        db.get_premium_status.return_value = PremiumStatus(
            permanent=True,
            stars_until=0,
            stars_charge_id="",
            stars_canceled=False,
            twitch_active=False,
            twitch_user_id="",
        )
        bot_data: dict = {}
        with (
            patch(
                "handlers.stream_preview.video_preview_ready",
                return_value=True,
            ),
            patch(
                "handlers.stream_preview.build_stream_video_mp4",
                return_value=captured,
            ) as build,
            patch(
                "handlers.stream_preview._edit_preview_media",
                new=AsyncMock(return_value=True),
            ) as edit,
            patch("handlers.stream_preview.forget_and_unlink") as forget,
        ):
            ok = await upgrade_placeholder_preview(
                MagicMock(),
                db,
                MagicMock(),
                sub,
                {"user_login": "x", "user_id": "9"},
                bot_data,
            )
        assert ok is True
        build.assert_called_once()
        assert build.call_args.kwargs.get("force") is False
        edit.assert_awaited_once()
        forget.assert_called_once_with(captured.path)
        assert 42 in bot_data.get("stream_preview_refresh_at", {})

    _asyncio.run(_preview_upgrade_edits_same_type())

    # Transient edit failures must not permanent-skip (sibling chats would freeze).
    from telegram.error import BadRequest as _BadRequest

    assert _sp._is_permanent_preview_edit_failure(
        _BadRequest("There is no media in the message to edit")
    )
    assert _sp._is_permanent_preview_edit_failure(
        _BadRequest("Wrong type of the web page content")
    )
    assert not _sp._is_permanent_preview_edit_failure(
        _BadRequest("Message to edit not found")
    )
    assert not _sp._is_permanent_preview_edit_failure(
        _BadRequest("Message_id_invalid")
    )
    assert not _sp._is_permanent_preview_edit_failure(
        _BadRequest("Message is not modified")
    )

    _bd_skip: dict = {}
    _sp._preview_skip_set(_bd_skip).add(767)
    _sp._clear_preview_skip(_bd_skip, 767)
    assert 767 not in _sp._preview_skip_set(_bd_skip)

    assert live_streams_from_poll_snapshot({}) == {}
    assert live_streams_from_poll_snapshot(
        {
            "last_live": {"u1": True, "u2": False},
            "last_streams": {"u1": {"user_login": "x", "thumbnail_url": "t"}},
        }
    ) == {
        "u1": {
            "user_login": "x",
            "thumbnail_url": "t",
            "user_id": "u1",
        }
    }
    assert JOB_CHECK_STREAMS == "check_streams"
    assert JOB_STREAM_PREVIEWS == "check_stream_previews"
    assert JOB_RGG_LIVE_UPDATES == "check_rgg_live_updates"
    import bot as _bot_mod

    assert "check_rgg_live_updates" in _inspect.getsource(_bot_mod.build_application)
    assert "STREAM_PREVIEW_REFRESH_SECONDS" in _inspect.getsource(_bot_mod)
    _bot_build = _inspect.getsource(_bot_mod.build_application)
    assert '_stream_job_kwargs("process_scheduled_broadcasts"' in _bot_build
    assert '"purge_stale_previous_messages", misfire_grace=' in _bot_build
    assert '"purge_due_dm_topic_user_messages", misfire_grace=' in _bot_build
    assert '_stream_job_kwargs("check_twitch_status"' in _bot_build
    assert '_stream_job_kwargs("check_cursor_status"' in _bot_build
    assert "check_posthog_status" not in _bot_build
    assert "check_polylane_status" not in _bot_build
    assert "poll_polylane_new_issues" not in _bot_build
    assert 'name="ai_clips_auto"' in _bot_build
    assert "poll_ai_clips_auto" in _bot_build
    assert 'name="purge_expired_clip_compilations"' in _bot_build
    assert "purge_expired_clip_compilations" in _bot_build
    assert "filters.ANIMATION" in _bot_build
    assert "filters.Document.GIF" in _bot_build
    # Edit image: checkbox toggles memory only; Apply/Skip/Delete persist.
    from handlers.wizard import receive_image_ask as _recv_image_ask

    _ask_src = _inspect.getsource(_recv_image_ask)
    assert "_persist_edit_image_fields" not in _ask_src
    _keep_src = _ask_src.split('action == "keep"', 1)[1].split("if action ==", 1)[0]
    assert "_save_edit_image" in _keep_src
    _toggle_src = _ask_src.split('"game_cover"', 1)[1].split(
        "# Add own image", 1
    )[0]
    assert "update_subscription" not in _toggle_src
    assert "_save_edit_image" not in _toggle_src
    assert "EVENT_JOB_MAX_INSTANCES" in _inspect.getsource(
        install_scheduler_visibility
    )
    assert "phases:" in _inspect.getsource(_notif.check_streams)

    _cap_sub = type(
        "S",
        (),
        {
            "message_template": "Live {name} / {game}",
            "twitch_username": "chelovekgleb",
            "image_position": "before",
            "owner_id": 1,
            "strip_name_mentions": False,
            "multistream_channels": "[]",
        },
    )()
    _cap_text, _cap_pm, _cap_above = _preview_caption(
        _cap_sub,
        {"user_login": "chelovekgleb", "game_name": "Just Chatting", "title": "Hi"},
        twitch=None,
    )
    assert "Just Chatting" in _cap_text and "Hi" in _cap_text
    assert _cap_above is False
    from handlers.manual_alerts import (
        active_manual_template,
        manual_alert_should_ask,
    )

    _manual_cap = type(
        "S",
        (),
        {
            "message_template": "",
            "manual_template": True,
            "manual_alert_text": "ручной текст стрима",
            "manual_alert_stream_id": "3175",
            "twitch_username": "kawaiiichka",
            "image_position": "before",
            "owner_id": 1,
            "strip_name_mentions": False,
            "multistream_channels": "[]",
            "notify_on_live": True,
            "schedule_reminder_minutes": 0,
        },
    )()
    _manual_text, _manual_pm, _manual_above = _preview_caption(
        _manual_cap,
        {
            "id": "3175",
            "user_login": "kawaiiichka",
            "game_name": "Art",
            "title": "Draw",
        },
        twitch=None,
    )
    assert _manual_text == "ручной текст стрима"
    assert _manual_pm is None
    from twitch import telegram_caption_length
    from handlers.delivery import caption_fits_telegram, image_position_for_send

    _html_caption = (
        '<tg-emoji emoji-id="1">✨</tg-emoji> '
        + ('<a href="https://example.com/very/long/path">link</a> ' * 40)
    )
    assert len(_html_caption) > 1024
    assert telegram_caption_length(_html_caption, html_mode=True) <= 1024
    assert caption_fits_telegram(_html_caption, html_mode=True)
    assert image_position_for_send(
        "before", _html_caption, html_mode=True
    ) == "before"
    _long_visible = "я" * 1100
    assert not caption_fits_telegram(_long_visible, html_mode=False)
    assert image_position_for_send(
        "before", _long_visible, html_mode=False
    ) == "after"
    assert image_position_for_send(
        "after", _long_visible, html_mode=False
    ) == "after"
    from twitch import telegram_truncate_utf16, telegram_utf16_length

    assert telegram_utf16_length("😀") == 2
    assert telegram_truncate_utf16("😀" * 10, 5) == "😀😀"
    _html_sub = type(
        "S",
        (),
        {
            "message_template": _html_caption + " {name}",
            "twitch_username": "chelovekgleb",
            "image_position": "before",
            "owner_id": 1,
            "strip_name_mentions": False,
            "multistream_channels": "[]",
        },
    )()
    _html_cap, _html_pm, _html_above = _preview_caption(
        _html_sub,
        {"user_login": "chelovekgleb", "game_name": "Just Chatting", "title": "Hi"},
        twitch=None,
    )
    assert "<tg-emoji" in _html_cap
    assert not _html_cap.endswith("…")
    assert _html_above is False
    assert active_manual_template(_manual_cap, "other") == ""
    assert manual_alert_should_ask(_manual_cap, "live")
    assert not manual_alert_should_ask(_manual_cap, "category")
    assert not manual_alert_should_ask(_manual_cap, "live", is_repeat=True)
    from db import open_database as _open_manual_db

    _from_db = _open_manual_db(Path(tempfile.mkdtemp()) / "manual_keep.db")
    _from_db.upsert_user(42)
    _sid = _from_db.add_subscription(
        42, "kawaiiichka", "1398", "", "dm", 42, None, manual_template=True
    )
    _from_db.save_manual_alert_text(_sid, 42, "держится весь стрим", "3175")
    _kept = _from_db.get_subscription(_sid, 42)
    assert _kept is not None
    assert active_manual_template(_kept, "3175") == "держится весь стрим"
    assert active_manual_template(_kept, "9999") == ""
    _f3 = _prev / "preview_selfcheck_stale.mp4"
    _f3.write_bytes(b"c")
    assert purge_stale_on_startup() >= 1
    assert not _f3.exists()
    assert (
        box_art_cdn_url("509658", width=1920, height=2560)
        == "https://static-cdn.jtvnw.net/ttv-boxart/509658-1920x2560.jpg"
    )

    class _CoverTwitch:
        def resolve_box_art_url(self, *, game_id: str = "", game_name: str = "", **_kw):
            if game_id:
                return f"https://cdn.example/{game_id}.jpg"
            if game_name:
                return f"https://cdn.example/name/{game_name}.jpg"
            return None

    cover_sub = type("S", (), {"image_file_id": GAME_COVER_IMAGE_ID})()
    assert (
        resolve_sub_image_photo(
            cover_sub, {"game_id": "509658", "game_name": "Just Chatting"}, _CoverTwitch()
        )
        == "https://cdn.example/509658.jpg"
    )
    # Schedule segments expose category{id,name}, not game_id/game_name.
    assert (
        resolve_sub_image_photo(
            cover_sub,
            {"category": {"id": "516575", "name": "VALORANT"}},
            _CoverTwitch(),
        )
        == "https://cdn.example/516575.jpg"
    )
    assert resolve_sub_image_photo(cover_sub, {}, _CoverTwitch()) is None

    class _RggCoverTwitch(_CoverTwitch):
        def resolve_igdb_cover_by_game_name(self, game_name: str = "", **_kw):
            if "Pedro" in str(game_name or ""):
                return "https://cdn.example/rgg-pedro.jpg"
            return None

    import rgg_land as _rgg_cover

    _orig_snap = _rgg_cover.get_player_snapshot
    try:
        _rgg_cover.get_player_snapshot = (  # type: ignore[assignment]
            lambda login, need_turn_cell=True: _rgg_cover.RggPlayerSnapshot(
                login=login,
                game="My Friend Pedro (Steam)",
                in_progress=True,
            )
        )
        assert (
            resolve_sub_image_photo(
                cover_sub,
                {
                    "title": "RGG Land ход 19",
                    "user_login": "unclebjorn",
                    "game_id": "509658",
                    "game_name": "Just Chatting",
                },
                _RggCoverTwitch(),
            )
            == "https://cdn.example/rgg-pedro.jpg"
        )
        # Helix real game → Helix cover even with RGG title + in-progress.
        assert (
            resolve_sub_image_photo(
                cover_sub,
                {
                    "title": "RGG Land ход 19",
                    "user_login": "unclebjorn",
                    "game_id": "516575",
                    "game_name": "VALORANT",
                },
                _RggCoverTwitch(),
            )
            == "https://cdn.example/516575.jpg"
        )
        # Completed-only (no «В процессе») → Helix Just Chatting cover.
        _rgg_cover.get_player_snapshot = (  # type: ignore[assignment]
            lambda login, need_turn_cell=True: _rgg_cover.RggPlayerSnapshot(
                login=login,
                game="Old Game (Steam)",
                in_progress=False,
            )
        )
        assert (
            resolve_sub_image_photo(
                cover_sub,
                {
                    "title": "RGG Land",
                    "user_login": "unclebjorn",
                    "game_id": "509658",
                    "game_name": "Just Chatting",
                },
                _RggCoverTwitch(),
            )
            == "https://cdn.example/509658.jpg"
        )
        # No RGG marker in title → Helix path.
        _rgg_cover.get_player_snapshot = (  # type: ignore[assignment]
            lambda login, need_turn_cell=True: _rgg_cover.RggPlayerSnapshot(
                login=login,
                game="My Friend Pedro (Steam)",
                in_progress=True,
            )
        )
        assert (
            resolve_sub_image_photo(
                cover_sub,
                {
                    "title": "Just Chatting chill",
                    "user_login": "unclebjorn",
                    "game_id": "509658",
                    "game_name": "Just Chatting",
                },
                _RggCoverTwitch(),
            )
            == "https://cdn.example/509658.jpg"
        )
    finally:
        _rgg_cover.get_player_snapshot = _orig_snap  # type: ignore[assignment]
    ai_sub = type("S", (), {"image_file_id": AI_GAME_COVER_IMAGE_ID})()
    assert (
        resolve_sub_image_photo(
            ai_sub, {"game_id": "509658", "game_name": "Just Chatting"}, _CoverTwitch()
        )
        is None
    )
    preview_sub = type("S", (), {"image_file_id": STREAM_PREVIEW_IMAGE_ID})()
    preview_url = resolve_sub_image_photo(
        preview_sub,
        {
            "thumbnail_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_x-{width}x{height}.jpg"
        },
        None,
    )
    assert preview_url is not None
    assert preview_url.startswith(
        "https://static-cdn.jtvnw.net/previews-ttv/live_user_x-1280x720.jpg"
    )
    assert resolve_sub_image_photo(preview_sub, {}, None) is None
    video_sub = type("S", (), {"image_file_id": STREAM_VIDEO_PREVIEW_IMAGE_ID})()
    video_thumb = resolve_sub_image_photo(
        video_sub,
        {
            "thumbnail_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_y-{width}x{height}.jpg"
        },
        None,
    )
    assert video_thumb is not None
    assert "live_user_y-1280x720.jpg" in video_thumb
    assert (
        resolve_sub_image_photo(
            type("S", (), {"image_file_id": "AgAC_custom"})(),
            None,
            None,
        )
        == "AgAC_custom"
    )
    assert (
        resolve_sub_image_photo(
            type("S", (), {"image_file_id": gif_id})(),
            None,
            None,
        )
        == "CgAC_gif"
    )
    from handlers.wizard import stored_cover_file_id_from_message
    from types import SimpleNamespace as _NS

    assert (
        stored_cover_file_id_from_message(
            _NS(photo=[_NS(file_id="AgAC_p")], animation=None)
        )
        == "AgAC_p"
    )
    assert stored_cover_file_id_from_message(
        _NS(photo=None, animation=_NS(file_id="CgAC_gif"))
    ) == gif_id

    async def _custom_gif_sends_animation() -> None:
        from unittest.mock import AsyncMock, MagicMock

        from handlers.delivery import _deliver_alert_content_plain

        bot = AsyncMock()
        bot.send_animation = AsyncMock(return_value=MagicMock(message_id=7))
        bot.send_photo = AsyncMock()
        msg = await _deliver_alert_content_plain(
            bot,
            chat_id=1,
            text="live",
            image_file_id=gif_id,
            image_position="before",
        )
        assert msg.message_id == 7
        bot.send_animation.assert_awaited()
        assert bot.send_animation.await_args.kwargs["animation"] == "CgAC_gif"
        bot.send_photo.assert_not_awaited()

    import asyncio as _asyncio_gif

    _asyncio_gif.run(_custom_gif_sends_animation())

    cleaned = strip_name_mentions_and_commands(
        "hi @shroud !drop @notarealuser123xx", _FakeTwitch()
    )
    assert "@shroud" not in cleaned
    assert "!drop" not in cleaned
    assert "@notarealuser123xx" in cleaned
    assert (
        render_template(
            "{name}",
            CHANNEL,
            name="play with @shroud !points",
            strip_name_mentions=True,
            twitch=_FakeTwitch(),
        )
        == "play with"
    )
    assert (
        render_template(
            "{name}",
            CHANNEL,
            name="play with @shroud !points",
            strip_name_mentions=False,
            twitch=_FakeTwitch(),
        )
        == "play with @shroud !points"
    )
    rich = render_template(
        "{username} {viewer_count} {tags} {is_mature} {game_id}",
        "x",
        "Game",
        "Title",
        stream={
            "viewer_count": 42,
            "tags": ["a", "b"],
            "is_mature": True,
            "game_id": "509658",
            "id": "99",
            "type": "live",
            "started_at": "2026-01-01T00:00:00Z",
            "thumbnail_url": "https://example.com/{width}x{height}.jpg",
            "language": "en",
        },
    )
    assert "42" in rich and "a, b" in rich and "18+" in rich and "509658" in rich
    assert "{game}" not in render_template("{game_id}", "u", "G", "N", stream={"game_id": "1"})
    assert render_template("{game_id}", "u", "G", "N", stream={"game_id": "1"}) == "1"
    assert (
        render_template(
            "in {minutes} min: {name}",
            "u",
            name="Soon",
            extra={"minutes": "15"},
        )
        == "in 15 min: Soon"
    )
    assert template_uses_html("<b>{username}</b> live")
    assert template_uses_html('<a href="https://x">{name}</a>')
    assert template_uses_html(
        '<tg-emoji emoji-id="123">😀</tg-emoji> {username}'
    )
    assert template_uses_html("<blockquote>{name}</blockquote>")
    assert template_uses_html('<span class="tg-spoiler">{game}</span>')
    assert template_uses_html("&lt;b&gt;{username}&lt;/b&gt;")
    assert not template_uses_html("{username} is live")
    from rich_template import (
        escape_rich_markdown,
        rich_markdown_to_plain,
        template_uses_rich_markdown,
    )

    assert template_uses_rich_markdown("**{username}** is live")
    assert template_uses_rich_markdown("# {username}\n{game}")
    assert template_uses_rich_markdown("- {username}\n- {game}")
    assert not template_uses_rich_markdown("{username} is live")
    assert not template_uses_rich_markdown("<b>{username}</b> live")
    assert not template_uses_html("**{username}** {game_igdb}")
    escaped_title = escape_rich_markdown("A *boss* [raid]")
    assert "\\*" in escaped_title and "\\[" in escaped_title
    rich_rendered = render_template(
        "**{username}** {name}",
        "shroud",
        "Just Chatting",
        "A *boss* [raid]",
        escape_rich=True,
    )
    assert rich_rendered.startswith("**shroud**")
    assert "\\*" in rich_rendered
    assert "boss" in rich_markdown_to_plain(rich_rendered)
    # Attach → Article: Telegram HTML converts to Rich Markdown for
    # advanced_mode users; plain text and unsupported input stay unchanged.
    from rich_template import html_to_rich_markdown

    assert html_to_rich_markdown("plain {username}") == ""
    assert html_to_rich_markdown("<b>{username}</b> live") == "**{username}** live"
    assert html_to_rich_markdown("<i>go</i> <s>no</s>") == "*go* ~~no~~"
    assert (
        html_to_rich_markdown('<a href="https://x.test">link</a>')
        == "[link](https://x.test)"
    )
    assert html_to_rich_markdown("<blockquote>a\nb</blockquote>tail") == (
        "> a\n> b\ntail"
    )
    underlined = html_to_rich_markdown("<u>under</u> <b>{username}</b>")
    assert underlined == "<u>under</u> **{username}**"
    assert template_uses_rich_markdown(underlined)
    assert template_uses_rich_markdown(
        html_to_rich_markdown("<code>x=1</code> and <b>bold</b>")
    )
    live_link = (
        '<a href="https://www.twitch.tv/mr_kislenlayn">'
        "{username} в эфире с игрой {game}. {name}</a>"
    )
    assert normalize_template_html(live_link) == live_link
    assert normalize_template_html("<div><b>Hi</b><br>there</div>") == (
        "<b>Hi</b>\nthere"
    )
    assert normalize_template_html('<span class="tg-spoiler">{game}</span>') == (
        "<tg-spoiler>{game}</tg-spoiler>"
    )
    assert normalize_template_html("A & B < C") == "A & B < C"
    pasted = (
        "<pre>&lt;a</pre> href=&quot;https://www.twitch.tv/mr_kislenlayn&quot;&gt; "
        "{username} <pre>в эфире с игрой</pre> {game}. {name}&lt;/a&gt;"
    )
    recovered = normalize_template_html(pasted)
    assert recovered.startswith(
        '<a href="https://www.twitch.tv/mr_kislenlayn">'
    )
    assert recovered.endswith("</a>")
    assert "{username}" in recovered and "{game}" in recovered
    assert "&lt;" not in recovered and "<pre>" not in recovered
    assert (
        render_template(live_link, "mr_kislenlayn", "Just Chatting", "Go")
        == '<a href="https://www.twitch.tv/mr_kislenlayn">'
        "mr_kislenlayn в эфире с игрой Just Chatting. Go</a>"
    )
    assert (
        render_template(
            "<b>{username}</b>",
            "a<b>c",
            escape_html=True,
        )
        == "<b>a&lt;b&gt;c</b>"
    )
    from twitch import template_has_link

    assert template_has_link("https://twitch.tv/{username}")
    assert template_has_link("see twitch.tv/foo")
    assert template_has_link("{username} live\n{url}")
    assert not template_has_link("Скоро стрим. Не забудь сделать анон")
    auth_url = t.build_authorize_url(
        redirect_uri="https://example.com/oauth/twitch/callback",
        state="abc",
    )
    assert "response_type=code" in auth_url
    assert "user%3Aread%3Afollows" in auth_url or "user:read:follows" in auth_url
    assert (
        "moderator%3Aread%3Afollowers" in auth_url
        or "moderator:read:followers" in auth_url
    )
    assert "user%3Aread%3Awhispers" in auth_url or "user:read:whispers" in auth_url
    assert "offline_access" not in auth_url
    assert "state=abc" in auth_url
    assert "force_verify" not in auth_url
    from twitch import (
        BOT_TWITCH_OAUTH_SCOPES,
        CLIPS_MANAGE_SCOPE,
        FOLLOWERS_SCOPE,
        GUEST_STAR_SCOPE,
    )

    assert "moderator:read:followers" in BOT_TWITCH_OAUTH_SCOPES
    assert "user:read:follows" in BOT_TWITCH_OAUTH_SCOPES
    assert CLIPS_MANAGE_SCOPE in BOT_TWITCH_OAUTH_SCOPES
    assert "channel:manage:clips" in BOT_TWITCH_OAUTH_SCOPES
    assert GUEST_STAR_SCOPE in BOT_TWITCH_OAUTH_SCOPES
    assert GUEST_STAR_SCOPE == "channel:read:guest_star"
    forced = t.build_authorize_url(
        redirect_uri="https://example.com/oauth/twitch/callback",
        state="abc",
        scopes=FOLLOWERS_SCOPE,
        force_verify=True,
    )
    assert "force_verify=true" in forced
    assert (
        "moderator%3Aread%3Afollowers" in forced
        or "moderator:read:followers" in forced
    )
    assert FOLLOWERS_SCOPE == "moderator:read:followers"
    state = create_pending_login_state(42, "ru")
    assert pop_pending_login_state(state) == (42, "ru", "import")
    assert pop_pending_login_state(state) is None
    state2 = create_pending_login_state(42, "en", purpose="schedule")
    assert pop_pending_login_state(state2) == (42, "en", "schedule")
    state3 = create_pending_login_state(7, "ru", purpose="whispers")
    assert pop_pending_login_state(state3) == (7, "ru", "whispers")
    assert WHISPERS_SCOPE == "user:read:whispers"
    import inspect as _inspect
    from eventsub import timestamp_fresh as _ts_fresh

    create_params = list(_inspect.signature(TwitchClient.create_whisper_eventsub).parameters)
    assert "user_access_token" not in create_params
    assert _ts_fresh("") is True

    import hashlib
    import hmac as hmac_mod
    from datetime import datetime as dt
    from i18n import t as i18n_t
    from eventsub import (
        collab_template_extra,
        format_whisper_alert,
        handle_eventsub_post,
        parse_channel_follow_event,
        parse_guest_star_guest_event,
        parse_whisper_event,
        remember_message_id,
        verify_signature,
        whisper_conversation_url,
    )

    secret = "s3cRe7s3cRe7"
    body = b'{"challenge":"abc-challenge"}'
    mid = "msg-fresh-1"
    ts = dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig = "sha256=" + hmac_mod.new(
        secret.encode(), (mid + ts).encode() + body, hashlib.sha256
    ).hexdigest()
    assert verify_signature(
        secret=secret, message_id=mid, timestamp=ts, body=body, signature=sig
    )
    assert not verify_signature(
        secret=secret, message_id=mid, timestamp=ts, body=body, signature="sha256=dead"
    )
    challenge = handle_eventsub_post(
        headers={
            "Twitch-Eventsub-Message-Id": mid,
            "Twitch-Eventsub-Message-Timestamp": ts,
            "Twitch-Eventsub-Message-Signature": sig,
            "Twitch-Eventsub-Message-Type": "webhook_callback_verification",
        },
        body=body,
        secret=secret,
    )
    assert challenge.status == 200
    assert challenge.body == b"abc-challenge"
    payload = {
        "subscription": {
            "id": "sub-1",
            "type": "user.whisper.message",
            "condition": {"user_id": "42"},
        },
        "event": {
            "from_user_id": "1",
            "from_user_login": "alice",
            "from_user_name": "Alice",
            "to_user_id": "42",
            "to_user_login": "bobby",
            "whisper_id": "w1",
            "whisper": {"text": "hi <b>there</b>"},
        },
    }
    parsed = parse_whisper_event(payload)
    assert parsed is not None
    assert parsed.from_user_login == "alice"
    assert parsed.text == "hi <b>there</b>"
    url = whisper_conversation_url(to_login="bobby", from_login="alice")
    assert url == "https://www.twitch.tv/popout/bobby/whisper"
    assert whisper_conversation_url() == "https://www.twitch.tv/inbox"
    formatted = format_whisper_alert("ru", parsed, url=url)
    assert "Alice" in formatted
    assert "@alice" not in formatted
    assert 'href="https://www.twitch.tv/alice"' in formatted
    assert ">alice</a>" in formatted
    assert "hi &lt;b&gt;there&lt;/b&gt;" in formatted
    assert "Открыть переписку" in formatted
    nbody = json.dumps(payload).encode()
    nid = "msg-notify-1"
    nts = dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    nsig = "sha256=" + hmac_mod.new(
        secret.encode(), (nid + nts).encode() + nbody, hashlib.sha256
    ).hexdigest()
    headers_n = {
        "Twitch-Eventsub-Message-Id": nid,
        "Twitch-Eventsub-Message-Timestamp": nts,
        "Twitch-Eventsub-Message-Signature": nsig,
        "Twitch-Eventsub-Message-Type": "notification",
    }
    first = handle_eventsub_post(headers=headers_n, body=nbody, secret=secret)
    assert first.status == 204 and first.whisper is not None
    dup = handle_eventsub_post(headers=headers_n, body=nbody, secret=secret)
    assert dup.status == 204 and dup.whisper is None

    gs_payload = {
        "subscription": {
            "id": "gs-1",
            "type": "channel.guest_star_guest.update",
            "condition": {
                "broadcaster_user_id": "1337",
                "moderator_user_id": "1337",
            },
        },
        "event": {
            "host_user_id": "1337",
            "host_user_login": "cool_host",
            "host_user_name": "Cool Host",
            "guest_user_id": "99",
            "guest_user_login": "guest_two",
            "guest_user_name": "Guest Two",
            "session_id": "sess-1",
            "state": "live",
            "slot_id": "1",
        },
    }
    gs_parsed = parse_guest_star_guest_event(gs_payload)
    assert gs_parsed is not None and gs_parsed.state == "live"
    assert gs_parsed.guest_user_login == "guest_two"
    collab_extra = collab_template_extra(
        guest_login="guest_two",
        guest_name="Guest Two",
    )
    assert collab_extra["guest_login"] == "guest_two"
    assert collab_extra["guest_name"] == "Guest Two"
    assert "twitch.tv/guest_two" in collab_extra["guest_url"]
    collab_txt = render_template(
        "Collab {username} + {guest_name} ({guest_login}) {guest_url}",
        "cool_host",
        extra=collab_extra,
    )
    assert "Guest Two" in collab_txt
    assert "guest_two" in collab_txt
    assert "twitch.tv/guest_two" in collab_txt
    assert "Стримлю вместе" not in i18n_t("collab_oauth_prompt", "ru")
    assert "отдельно" in i18n_t("collab_template_prompt", "ru", placeholders_link="x")
    assert "{guest_login}" in i18n_t("placeholders_page_body", "ru")
    assert i18n_t("collab_template_prompt", "ru", placeholders_link="x")
    assert i18n_t("edit_collab_prompt", "ru", sub_id=1, current="x", placeholders_link="x")
    assert i18n_t("advanced_options_collab", "ru")
    assert i18n_t("collab_notify_mode_prompt", "ru")
    assert i18n_t("collab_notify_mode_send_new", "ru")
    assert i18n_t("collab_notify_mode_edit_previous", "ru")
    assert i18n_t("edit_collab_notify_mode_prompt", "ru", sub_id=1)
    from i18n import collab_notify_mode_keyboard

    kn_default = collab_notify_mode_keyboard("ru", edit_previous=False)
    kn_cbs = [
        b.callback_data
        for row in kn_default.inline_keyboard
        for b in row
    ]
    assert kn_cbs == [
        "collab_notify:toggle:new",
        "collab_notify:toggle:edit",
        "collab_notify:next",
    ]
    assert kn_default.inline_keyboard[0][0].text.startswith("✅")
    assert kn_default.inline_keyboard[1][0].text.startswith("⬜️")
    kn_edit = collab_notify_mode_keyboard("ru", edit_previous=True)
    assert kn_edit.inline_keyboard[0][0].text.startswith("⬜️")
    assert kn_edit.inline_keyboard[1][0].text.startswith("✅")
    from db import open_database
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        db = open_database(Path(tmp) / "collab_tpl.db")
        sid = db.add_subscription(
            owner_id=1,
            twitch_username="host",
            twitch_user_id="1337",
            message_template="live {username}",
            dest_type="dm",
            chat_id=1,
            thread_id=None,
            notify_on_collab=True,
            collab_message_template="collab {guest_login}",
            collab_edit_previous=True,
        )
        sub = db.get_subscription_by_id(sid)
        assert sub is not None
        assert sub.collab_message_template == "collab {guest_login}"
        assert sub.collab_edit_previous is True
        listed = db.list_collab_subscriptions_for_host("1337")
        assert len(listed) == 1
        db.update_subscription(sid, 1, collab_message_template="", collab_edit_previous=False)
        assert db.list_collab_subscriptions_for_host("1337") == []
    gbody = json.dumps(gs_payload).encode()
    gid = "msg-gs-1"
    gts = dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gsig = "sha256=" + hmac_mod.new(
        secret.encode(), (gid + gts).encode() + gbody, hashlib.sha256
    ).hexdigest()
    gs_result = handle_eventsub_post(
        headers={
            "Twitch-Eventsub-Message-Id": gid,
            "Twitch-Eventsub-Message-Timestamp": gts,
            "Twitch-Eventsub-Message-Signature": gsig,
            "Twitch-Eventsub-Message-Type": "notification",
        },
        body=gbody,
        secret=secret,
    )
    assert gs_result.status == 204 and gs_result.guest_star is not None
    assert gs_result.guest_star.session_id == "sess-1"
    follow_payload = {
        "subscription": {"id": "sub-follow-1", "type": "channel.follow"},
        "event": {
            "user_id": "9",
            "user_login": "newbie",
            "user_name": "Newbie",
            "broadcaster_user_id": "1337",
            "followed_at": "2026-12-24T10:00:00Z",
        },
    }
    follow_parsed = parse_channel_follow_event(follow_payload)
    assert follow_parsed is not None
    assert follow_parsed.user_login == "newbie"
    assert follow_parsed.subscription_id == "sub-follow-1"
    fbody = json.dumps(follow_payload).encode()
    fid = "msg-follow-1"
    fts = dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fsig = "sha256=" + hmac_mod.new(
        secret.encode(), (fid + fts).encode() + fbody, hashlib.sha256
    ).hexdigest()
    follow_result = handle_eventsub_post(
        headers={
            "Twitch-Eventsub-Message-Id": fid,
            "Twitch-Eventsub-Message-Timestamp": fts,
            "Twitch-Eventsub-Message-Signature": fsig,
            "Twitch-Eventsub-Message-Type": "notification",
        },
        body=fbody,
        secret=secret,
    )
    assert follow_result.status == 204 and follow_result.channel_follow is not None
    assert follow_result.channel_follow.broadcaster_user_id == "1337"
    assert remember_message_id(nid) is False
    assert i18n_t("whisper_alerts_enable", "ru") == "Включить"
    assert "личных сообщениях" in i18n_t("whisper_alerts_screen", "ru")
    assert i18n_t("btn_whisper_alerts", "ru")
    assert "Follow/Unfollow" in i18n_t("new_sub_other_prompt", "ru")
    assert "AI-клип" in i18n_t("new_sub_other_prompt", "ru")
    assert "Premium" in i18n_t("new_sub_other_prompt", "ru")
    assert "информация об игре" in i18n_t("new_sub_other_prompt", "ru")
    assert "статистика канала" in i18n_t("new_sub_other_prompt", "ru")
    fm_ru = i18n_t("follow_monitor_screen", "ru")
    assert "Premium" in fm_ru
    assert "мониторинг" in fm_ru.lower() or "Monitor" in fm_ru
    assert "Premium" in i18n_t("follow_monitor_screen", "en")
    assert "Follow/Unfollow" in i18n_t("new_sub_other_prompt", "en")
    assert "AI clip" in i18n_t("new_sub_other_prompt", "en")
    assert "game info" in i18n_t("new_sub_other_prompt", "en").lower()
    assert "channel stats" in i18n_t("new_sub_other_prompt", "en").lower()
    # channel_stats OAuth must not call Helix followed-channels (no follows scope).
    from pathlib import Path as _Path

    _health = (_Path(__file__).resolve().parents[1] / "health.py").read_text(
        encoding="utf-8"
    )
    _oauth_skip = _health.split("if purpose in (", 1)[1].split("):", 1)[0]
    assert '"channel_stats"' in _oauth_skip

    created = parse_posthog_issue_payload(
        {
            "kind": "$error_tracking_issue_created",
            "name": "ValueError: boom",
            "description": "Traceback…",
            "fingerprint": "abc",
            "url": "https://us.posthog.com/project/1/error_tracking/x",
        }
    )
    assert created is not None
    assert created["kind"] == "created"
    assert created["name"].startswith("ValueError")
    reopened = parse_posthog_issue_payload(
        {
            "event": {
                "event": "$error_tracking_issue_reopened",
                "properties": {
                    "name": "KeyError",
                    "description": "missing",
                    "fingerprint": "fp1",
                },
            }
        }
    )
    assert reopened is not None and reopened["kind"] == "reopened"
    spiking = parse_posthog_issue_payload(
        {
            "kind": "$error_tracking_issue_spiking",
            "name": "TimeoutError",
            "description": "poll loop",
            "fingerprint": "fp-spike",
            "current_bucket_value": "12",
            "computed_baseline": "2",
            "url": "https://us.posthog.com/project/1/error_tracking/x",
        }
    )
    assert spiking is not None and spiking["kind"] == "spiking"
    assert spiking["current_bucket_value"] == "12"
    assert spiking["computed_baseline"] == "2"
    assert parse_posthog_issue_payload(
        {
            "event": {
                "event": "$error_tracking_issue_spiking",
                "properties": {
                    "name": "Burst",
                    "fingerprint": "fp2",
                    "current_bucket_value": "9",
                    "computed_baseline": "1.5",
                },
            }
        }
    )["kind"] == "spiking"
    report = parse_posthog_issue_payload(
        {
            "kind": "$scout_report_emitted",
            "title": "fix(bot): example",
            "summary": "Something broke",
            "report_url": "https://us.posthog.com/project/1/inbox/reports/x",
            "outcome": "surfaced",
        }
    )
    assert report is not None and report["kind"] == "report"
    assert parse_posthog_issue_payload(
        {
            "kind": "$scout_report_emitted",
            "title": "held back",
            "outcome": "held_back",
        }
    ) is None
    assert _is_unchanged_message_edit(
        BadRequest(
            "Message is not modified: specified new message content and reply markup "
            "are exactly the same as a current content and reply markup of the message"
        )
    )
    assert not _is_unchanged_message_edit(BadRequest("Chat not found"))
    assert not _is_unchanged_message_edit(RuntimeError("not modified"))
    from handlers.delivery import _is_message_already_gone_delete_error

    assert _is_message_already_gone_delete_error(
        BadRequest("Message to delete not found")
    )
    assert _is_message_already_gone_delete_error(
        BadRequest("Bad Request: message not found")
    )
    assert not _is_message_already_gone_delete_error(
        BadRequest("Message can't be deleted")
    )
    assert not _is_message_already_gone_delete_error(
        Forbidden("not enough rights to delete")
    )
    assert _is_stale_callback_query(
        BadRequest(
            "Query is too old and response timeout expired or query id is invalid"
        )
    )
    assert _is_stale_callback_query(BadRequest("query id is invalid"))
    assert not _is_stale_callback_query(BadRequest("Chat not found"))
    assert not _is_stale_callback_query(RuntimeError("query is too old"))
    with tempfile.TemporaryDirectory() as tmp:
        seen_path = Path(tmp) / "posthog_seen_reports.json"
        assert _load_posthog_seen_report_ids(seen_path) == set()
        _save_posthog_seen_report_ids(seen_path, {"b", "a"})
        assert _load_posthog_seen_report_ids(seen_path) == {"a", "b"}
        from handlers.monitoring import (
            mark_posthog_issue_notified,
            should_notify_posthog_issue,
        )

        cooldown_path = Path(tmp) / "posthog_issue_notify_cooldown.json"
        payload_a = {
            "kind": "created",
            "name": "ValueError: boom",
            "fingerprint": "fp-cooldown",
        }
        payload_reopen = {
            "kind": "reopened",
            "name": "ValueError: boom",
            "fingerprint": "fp-cooldown",
        }
        assert should_notify_posthog_issue(
            payload_a, now=1_000.0, path=cooldown_path, cooldown_sec=60
        )
        mark_posthog_issue_notified(payload_a, now=1_000.0, path=cooldown_path)
        assert not should_notify_posthog_issue(
            payload_reopen, now=1_030.0, path=cooldown_path, cooldown_sec=60
        )
        assert should_notify_posthog_issue(
            payload_reopen, now=1_070.0, path=cooldown_path, cooldown_sec=60
        )
    assert _is_http_timeout(TimeoutError("timed out"))
    import urllib.error

    assert _is_http_timeout(urllib.error.URLError(TimeoutError("timed out")))
    assert not _is_http_timeout(urllib.error.URLError("connection refused"))
    assert not _is_http_timeout(RuntimeError("boom"))
    import socket
    import ssl

    assert _is_transient_network_error(
        urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
    )
    assert _is_transient_network_error(
        urllib.error.URLError(OSError(101, "Network is unreachable"))
    )
    assert _is_transient_network_error(ConnectionResetError("reset"))
    assert not _is_transient_network_error(
        urllib.error.HTTPError("https://x", 401, "Unauthorized", None, None)
    )
    assert not _is_transient_network_error(
        urllib.error.URLError(ssl.SSLCertVerificationError("bad cert"))
    )
    assert not _is_transient_network_error(ValueError("bad json"))
    assert parse_posthog_issue_payload({"event": {"event": "$pageview"}}) is None
    hostkey = parse_hostkey_login_payload(
        {
            "ip": "1.2.3.4",
            "email": "ops@example.com",
            "success": "1",
            "time": "2026-11-30 12:00:00",
            "name": "prod-key",
            "extra_field": "x",
        }
    )
    assert hostkey["ip"] == "1.2.3.4"
    assert hostkey["email"] == "ops@example.com"
    assert hostkey["key_name"] == "prod-key"
    assert "extra_field=x" in hostkey["detail"]
    assert TwitchClient.is_one_off_schedule_forbidden(
        Exception("403 Client Error: single segment creation not authorized for url: x")
    )
    assert not TwitchClient.is_one_off_schedule_forbidden(Exception("rate limit exceeded"))
    assert TwitchClient.is_recurring_start_forbidden(
        Exception(
            "400 Client Error: FirstOccurrenceDate can't set FirstOccurrenceDate "
            "on recurring segments for url: https://api.twitch.tv/helix/schedule/segment"
        )
    )
    # Overlap / conflict copy must not look like FirstOccurrenceDate (blocks recurring fallback).
    assert not TwitchClient.is_recurring_start_forbidden(
        Exception(
            "400 Client Error: start time conflicts with an existing recurring "
            "segment for url: https://api.twitch.tv/helix/schedule/segment"
        )
    )
    assert TwitchClient.is_recurring_start_forbidden(
        Exception(
            "400 Client Error: can't set start time on recurring segments for url: x"
        )
    )
    assert TwitchClient.is_overlapping_schedule(
        Exception("400 Client Error: Segment cannot create overlapping segment for url: x")
    )
    from datetime import datetime as _dt, timezone as _tz

    _now = _dt(2026, 9, 10, 12, 0, tzinfo=_tz.utc)
    assert TwitchClient.vacation_active(
        {"start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-30T23:59:59Z"},
        now=_now,
    )
    assert not TwitchClient.vacation_active(None, now=_now)

    from handlers.stream_schedule import _today_skippable_segment_ids
    from datetime import timezone as _tzinfo
    from unittest.mock import MagicMock as _MM

    _skip_tz = _tzinfo.utc
    _skip_client = _MM()
    _skip_client._parse_schedule_time = TwitchClient._parse_schedule_time
    _skip_client.get_schedule_segments = _MM(
        return_value=[
            {
                "id": "past",
                "start_time": "2026-09-10T10:00:00Z",
                "canceled_until": None,
            },
            {
                "id": "future",
                "start_time": "2026-09-10T18:00:00Z",
                "canceled_until": None,
            },
            {
                "id": "canceled",
                "start_time": "2026-09-10T20:00:00Z",
                "canceled_until": "2026-09-10T22:00:00Z",
            },
            {
                "id": "tomorrow",
                "start_time": "2026-09-11T12:00:00Z",
                "canceled_until": None,
            },
        ]
    )
    assert _today_skippable_segment_ids(
        _skip_client, "b1", local_tz=_skip_tz, now=_now
    ) == ["future"]
    overlap_ids = TwitchClient.overlapping_schedule_segment_ids(
        [
            {
                "id": "seg-a",
                "start_time": "2026-08-10T12:30:00Z",
                "end_time": "2026-08-10T14:30:00Z",
            },
            {
                "id": "seg-b",
                "start_time": "2026-08-11T12:30:00Z",
                "end_time": "2026-08-11T14:30:00Z",
            },
        ],
        start_time="2026-08-10T12:30:00Z",
        duration=120,
    )
    assert overlap_ids == ["seg-a"]
    # 14:30–17:30 + new 17:00×3h → shorten earlier; later neighbors are kept
    # (new duration is capped separately via cap_duration_before_later_segments).
    plans = TwitchClient.plan_overlap_resolutions(
        [
            {
                "id": "earlier",
                "start_time": "2026-09-23T11:30:00Z",
                "end_time": "2026-09-23T14:30:00Z",
            },
            {
                "id": "inside",
                "start_time": "2026-09-23T15:00:00Z",
                "end_time": "2026-09-23T16:00:00Z",
            },
            {
                "id": "same-start",
                "start_time": "2026-09-23T14:00:00Z",
                "end_time": "2026-09-23T15:00:00Z",
            },
            {
                "id": "later-day",
                "start_time": "2026-09-24T11:30:00Z",
                "end_time": "2026-09-24T14:30:00Z",
            },
        ],
        start_time="2026-09-23T14:00:00Z",
        duration=180,
    )
    assert plans == [
        ("earlier", "shorten", 150),
        ("same-start", "delete", None),
    ]
    # Existing 17:00 + new 14:30×3h → cap new duration to 150 (end at 17:00)
    assert (
        TwitchClient.cap_duration_before_later_segments(
            [
                {
                    "id": "later",
                    "start_time": "2026-09-23T14:00:00Z",
                    "end_time": "2026-09-23T16:00:00Z",
                }
            ],
            start_time="2026-09-23T11:30:00Z",
            duration=180,
        )
        == 150
    )
    # clear_channel_schedule: one Helix page per round + stop after recurring delete
    # (full pagination would DELETE ~1000 sibling occurrence ids of one series).
    from unittest.mock import patch

    clear_client = TwitchClient()
    page_calls: list[dict] = []
    deleted: list[str] = []

    def _fake_segments(bid, **kwargs):
        page_calls.append(kwargs)
        if len(page_calls) == 1:
            return [
                {
                    "id": f"occ-{i}",
                    "is_recurring": True,
                    "start_time": f"2026-09-{25 + i:02d}T11:30:00Z",
                }
                for i in range(25)
            ]
        return []

    def _fake_delete(_token, _bid, sid):
        deleted.append(sid)

    with (
        patch.object(clear_client, "get_schedule_segments", side_effect=_fake_segments),
        patch.object(clear_client, "delete_schedule_segment", side_effect=_fake_delete),
    ):
        n = clear_client.clear_channel_schedule("tok", "broadcaster")
    assert n == 1
    assert deleted == ["occ-0"]
    assert page_calls[0].get("max_pages") == 1
    assert all(c.get("max_pages") == 1 for c in page_calls)
    # Non-affiliate replace: delete + create with prefer_recurring (no PATCH start_time).
    replace_client = TwitchClient()
    replace_calls: list[tuple] = []

    def _fake_replace_delete(*args, **kwargs):
        sid = args[2] if len(args) > 2 else kwargs.get("segment_id")
        replace_calls.append(("delete", sid))

    def _fake_replace_create(*_args, **kwargs):
        replace_calls.append(("create", kwargs.get("is_recurring")))
        if not kwargs.get("is_recurring"):
            raise Exception(
                "403 Client Error: single segment creation not authorized for url: x"
            )
        return {"data": {"segments": [{"id": "new"}]}}

    with (
        patch.object(
            replace_client, "delete_schedule_segment", side_effect=_fake_replace_delete
        ),
        patch.object(
            replace_client, "create_schedule_segment", side_effect=_fake_replace_create
        ),
    ):
        _body, used_rec = replace_client.update_schedule_segment_with_overlap_replace(
            "tok",
            "broadcaster",
            "old-seg",
            start_time="2026-10-09T12:30:00Z",
            timezone="Europe/Moscow",
            duration=120,
            title="Roulette",
            prefer_recurring=True,
        )
    assert used_rec is True
    assert replace_calls == [("delete", "old-seg"), ("create", True)]
    from datetime import date as _date, timezone as _tzinfo, timedelta as _td
    from handlers.stream_schedule import (
        _format_week_slots_preview,
        _remaining_week_dates,
        _slots_from_segments,
    )

    wed = _date(2026, 10, 7)  # Wednesday
    rem = _remaining_week_dates(wed)
    assert rem[0] == wed and rem[-1] == _date(2026, 10, 11)  # Sun
    assert len(rem) == 5
    preview_slots = [
        {"date": wed, "time": "15:30", "game": "Deponia <v1>"},
        {
            "date": _date(2026, 10, 8),
            "time": "18:00",
            "game": "Just Chatting",
            "description": "Вечерний чат",
        },
    ]
    preview = _format_week_slots_preview("ru", preview_slots)
    assert "Актуальные слоты до конца недели:" in preview
    assert "режим отпуска" not in preview
    assert "- 7 октября <code>15:30 Deponia &lt;v1&gt;</code>" in preview
    assert "- 8 октября <code>18:00 Just Chatting | Вечерний чат</code>" in preview
    preview_vac = _format_week_slots_preview(
        "ru", preview_slots, on_vacation=True
    )
    assert "Актуальные слоты до конца недели (режим отпуска):" in preview_vac
    assert _format_week_slots_preview("en", []) == ""

    week_client = TwitchClient.__new__(TwitchClient)
    local = _tzinfo(_td(hours=3))
    week_slots = _slots_from_segments(
        week_client,
        [
            {
                "id": "s1",
                "title": "Deponia",
                "start_time": "2026-10-07T12:30:00Z",  # 15:30 UTC+3
            },
            {
                "id": "s2",
                "title": "Past",
                "start_time": "2026-10-05T12:00:00Z",  # Mon — before Wed
            },
            {
                "id": "s3",
                "title": "Next week",
                "start_time": "2026-10-12T12:00:00Z",  # next Mon
            },
        ],
        allowed_days=set(rem),
        local_tz=local,
    )
    assert len(week_slots) == 1
    assert week_slots[0]["time"] == "15:30"
    assert week_slots[0]["game"] == "Deponia"
    from twitch import SCHEDULE_OAUTH_SCOPES, SCHEDULE_SCOPE

    assert SCHEDULE_SCOPE in SCHEDULE_OAUTH_SCOPES
    from health import _html_page
    from i18n import t as tr

    assert "Partner/Affiliate" in tr("stream_schedule_publish_ok_recurring", "en")
    assert "Partner/Affiliate" in tr("stream_schedule_publish_ok_recurring", "ru")
    assert "понедельник" in tr("stream_schedule_publish_deferred", "ru")
    assert "Monday" in tr("stream_schedule_publish_deferred", "en")
    assert "Partner/Affiliate" in tr("stream_schedule_publish_deferred", "ru")
    from handlers.stream_schedule import (
        _is_twitch_partner_or_affiliate,
        _should_defer_week_schedule,
        deferred_schedule_at_iso,
    )

    assert _is_twitch_partner_or_affiliate({"broadcaster_type": "partner"})
    assert _is_twitch_partner_or_affiliate({"broadcaster_type": "affiliate"})
    assert not _is_twitch_partner_or_affiliate({"broadcaster_type": ""})
    assert _should_defer_week_schedule(
        clear_mode="all", entries=[{"date": "2099-01-05"}], is_partner=False
    )
    assert not _should_defer_week_schedule(
        clear_mode="all", entries=[{"date": "2099-01-05"}], is_partner=True
    )
    assert not _should_defer_week_schedule(
        clear_mode="overlap", entries=[{"date": "2099-01-05"}], is_partner=False
    )
    at = deferred_schedule_at_iso([{"date": "2099-01-05", "time": "15:00"}], 180)
    assert at and at.startswith("2099-01-04T")  # UTC+3 → Monday 00:00 = Sun 21:00 UTC
    assert "UTC+3" in tr("stream_schedule_tz_prompt", "ru")
    assert "UTC-5" in tr("stream_schedule_tz_prompt", "en")
    assert "New York" in tr("stream_schedule_tz_prompt", "en")
    assert tr("stream_schedule_mode_tz_btn", "ru")
    assert tr("stream_schedule_mode_tz_btn", "en")
    assert tr("stream_schedule_mode_vacation_btn", "ru")
    assert tr("stream_schedule_mode_vacation_btn", "en")
    assert tr("stream_schedule_mode_skip_today_btn", "ru")
    assert tr("stream_schedule_mode_skip_today_btn", "en")
    assert "Пропустить сегодняшний эфир" in tr("stream_schedule_mode_skip_today_btn", "ru")
    assert "Skip today’s stream" in tr("stream_schedule_mode_skip_today_btn", "en") or "Skip today's stream" in tr(
        "stream_schedule_mode_skip_today_btn", "en"
    )
    assert tr("stream_schedule_skip_today_ok", "ru")
    assert tr("stream_schedule_skip_today_ok", "en")
    assert "{count}" in tr("stream_schedule_skip_today_ok_n", "ru")
    assert tr("stream_schedule_skip_today_none", "en")
    assert "{error}" in tr("stream_schedule_skip_today_fail", "ru")
    assert "Работа с расписанием Twitch" in tr("premium_feat_schedule_publish", "ru")
    assert "Twitch schedule tools" in tr("premium_feat_schedule_publish", "en")
    assert tr("premium_feat_schedule_publish_desc", "ru")
    assert tr("premium_feat_schedule_publish_desc", "en")
    assert "пропуск" in tr("premium_feat_schedule_publish_desc", "ru").lower() or "сегодняшн" in tr(
        "premium_feat_schedule_publish_desc", "ru"
    ).lower()
    assert "{start_date}" in tr("stream_schedule_vacation_ok", "ru")
    assert "{start_date}" in tr("stream_schedule_vacation_ok_auto", "ru")
    assert "{end_date}" in tr("stream_schedule_vacation_ok_auto", "ru")
    assert tr("stream_schedule_vacation_already", "ru")
    assert tr("stream_schedule_vacation_exit_btn", "ru")
    assert tr("stream_schedule_vacation_fix_btn", "ru")
    assert tr("stream_schedule_vacation_manual_exit_ok", "en")
    assert "{error}" in tr("stream_schedule_vacation_exit_fail", "en")
    assert "{error}" in tr("stream_schedule_vacation_auto_exit_fail", "ru")
    assert tr("stream_schedule_vacation_auto_exit_no_token", "ru")
    assert tr("stream_schedule_vacation_auto_exit_no_scope", "en")
    assert tr("stream_schedule_vacation_api_error", "ru")
    assert tr("stream_schedule_vacation_not_found", "en")
    assert "15:30" in tr("stream_schedule_slots_prompt", "ru", date="пн")
    assert tr("stream_schedule_slots_invalid", "en")
    assert tr("stream_schedule_duration_prompt", "ru")
    assert tr("stream_schedule_duration_prompt_keep", "ru")
    assert tr("stream_schedule_add_slot", "en")
    assert tr("stream_schedule_delete_slot", "en")
    assert tr("stream_schedule_deleted_slots", "en", count=2)
    assert "Пример" not in tr("stream_schedule_mode_intro", "ru")
    assert "Example" not in tr("stream_schedule_mode_intro", "en")
    assert tr("stream_schedule_mode_week_slots", "ru")
    assert tr("stream_schedule_mode_week_slots", "en")
    assert "режим отпуска" in tr("stream_schedule_mode_week_slots_vacation", "ru")
    assert "vacation mode" in tr("stream_schedule_mode_week_slots_vacation", "en")
    assert "Пример" not in tr("stream_schedule_intro", "ru")
    assert "Example" not in tr("stream_schedule_intro", "en")
    assert "Sovereign" not in tr("stream_schedule_intro", "ru")
    assert "Sovereign" not in tr("stream_schedule_mode_intro", "ru")
    assert "{date}" in tr("stream_schedule_err_generic", "ru")
    assert tr("stream_schedule_duration_unsure", "en")
    from i18n import (
        main_menu,
        admin_menu,
        bot_settings_menu,
        other_menu,
        settings_menu,
        subscriptions_menu,
        stream_schedule_duration_keyboard,
        watch_cats_nav_keyboard,
        watch_suggest_keyboard,
    )

    for loc in SUPPORTED_LOCALES:
        main_kb = main_menu(loc).keyboard
        assert main_menu(loc).is_persistent is True
        main_btns = [b.text for row in main_kb for b in row]
        assert btn("other", loc) in main_btns
        assert btn("alert_history", loc) in main_btns
        assert btn("list", loc) in main_btns
        assert btn("manage", loc) not in main_btns
        assert btn("create_schedule", loc) not in main_btns
        assert btn("watch", loc) not in main_btns
        assert main_btns.index(btn("list", loc)) < main_btns.index(
            btn("alert_history", loc)
        )
        assert main_btns.index(btn("alert_history", loc)) < main_btns.index(
            btn("other", loc)
        )
        assert main_btns.index(btn("other", loc)) < main_btns.index(
            btn("settings", loc)
        )
        other_settings_row = next(
            row
            for row in main_kb
            if btn("other", loc) in [b.text for b in row]
        )
        assert [b.text for b in other_settings_row] == [
            btn("other", loc),
            btn("settings", loc),
        ]
        feedback_row = next(
            row
            for row in main_kb
            if btn("feedback", loc) in [b.text for b in row]
        )
        assert [b.text for b in feedback_row] == [btn("feedback", loc)]
        admin_main = main_menu(loc, is_admin=True).keyboard
        help_admin_row = next(
            row
            for row in admin_main
            if btn("feedback", loc) in [b.text for b in row]
        )
        assert [b.text for b in help_admin_row] == [
            btn("feedback", loc),
            btn("admin", loc),
        ]
        other_kb = other_menu(loc).keyboard
        assert [[b.text for b in row] for row in other_kb] == [
            [btn("ai_clips", loc), btn("vod_proxy", loc)],
            [btn("whisper_alerts", loc), btn("create_schedule", loc)],
            [btn("chat", loc), btn("game_info", loc)],
            [btn("follow_monitor", loc)],
            [btn("watch", loc)],
            [btn("channel_stats", loc)],
            [btn("back", loc)],
        ]
        from i18n import subscriptions_menu_inline, wizard_nav_inline

        subs_kb = subscriptions_menu(loc).keyboard
        assert [[b.text for b in row] for row in subs_kb] == [
            [btn("back", loc)],
        ]
        subs_kb_pause = subscriptions_menu(loc, pause_notifications=True).keyboard
        assert [[b.text for b in row] for row in subs_kb_pause] == [
            [btn("pause_notifications", loc), btn("back", loc)],
        ]
        subs_kb_full = subscriptions_menu(
            loc, cart=True, pause_notifications=True
        ).keyboard
        assert [[b.text for b in row] for row in subs_kb_full] == [
            [btn("cart", loc), btn("pause_notifications", loc)],
            [btn("back", loc)],
        ]
        for subs_rows in (subs_kb, subs_kb_pause, subs_kb_full):
            for i, row in enumerate(subs_rows):
                if i == len(subs_rows) - 1 and len(row) == 1:
                    continue
                assert len(row) == 2, (
                    f"subscriptions_menu row {i} must be paired: "
                    f"{[b.text for b in row]}"
                )
        subs_inline = subscriptions_menu_inline(
            loc, delete=True, cart=True, pause_notifications=True
        )
        assert [
            [(b.text, b.callback_data) for b in row]
            for row in subs_inline.inline_keyboard
        ] == [
            [
                (btn("delete", loc), "menu_subs:delete"),
            ],
            [
                (btn("cart", loc), "menu_subs:cart"),
            ],
            [
                (btn("pause_notifications", loc), "menu_subs:pause"),
            ],
        ]
        wiz_nav = wizard_nav_inline(loc)
        assert [
            [(b.text, b.callback_data) for b in row]
            for row in wiz_nav.inline_keyboard
        ] == [
            [
                (btn("wizard_back", loc), "wizard_nav:back"),
                (btn("wizard_cancel", loc), "wizard_nav:cancel"),
            ],
        ]
        settings_kb = settings_menu(loc).keyboard
        bot_settings_kb = bot_settings_menu(loc).keyboard
        ignored_row = next(
            row
            for row in bot_settings_kb
            if btn("ignored_words", loc) in [b.text for b in row]
        )
        assert btn("ignored_words", loc) in [b.text for b in ignored_row]
        assert btn("advanced_mode", loc) not in [
            b.text for row in settings_kb for b in row
        ]
        assert btn("message_draft", loc) not in [
            b.text for row in settings_kb for b in row
        ]
        assert any(
            btn("bot_settings", loc) in [b.text for b in row] for row in settings_kb
        )
        sys_row = next(
            row
            for row in settings_kb
            if btn("sys_notifications", loc) in [b.text for b in row]
        )
        assert [b.text for b in sys_row] == [btn("sys_notifications", loc)]
        partner_row = next(
            row
            for row in settings_kb
            if btn("partner", loc) in [b.text for b in row]
        )
        assert [b.text for b in partner_row] == [
            btn("partner", loc),
            btn("back", loc),
        ]
        assert btn("default_alert_settings", loc) not in [
            b.text for row in settings_kb for b in row
        ]
        assert any(
            btn("back", loc) in [b.text for b in row] for row in settings_kb
        )
        lang_row = next(
            row
            for row in bot_settings_kb
            if btn("language", loc) in [b.text for b in row]
        )
        assert {b.text for b in lang_row} == {
            btn("ignored_words", loc),
            btn("language", loc),
        }
        auth_row = next(
            row
            for row in bot_settings_kb
            if btn("auth_tokens", loc) in [b.text for b in row]
        )
        assert {b.text for b in auth_row} == {
            btn("auth_tokens", loc),
            btn("topics_support", loc),
        }
        team_idx = next(
            i
            for i, row in enumerate(bot_settings_kb)
            if btn("team_work", loc) in [b.text for b in row]
        )
        defaults_idx = next(
            i
            for i, row in enumerate(bot_settings_kb)
            if btn("default_alert_settings", loc) in [b.text for b in row]
        )
        assert [b.text for b in bot_settings_kb[team_idx]] == [btn("team_work", loc)]
        assert [b.text for b in bot_settings_kb[defaults_idx]] == [
            btn("default_alert_settings", loc)
        ]
        assert team_idx < defaults_idx
        back_row = next(
            row
            for row in bot_settings_kb
            if btn("back_settings", loc) in [b.text for b in row]
        )
        assert [b.text for b in back_row] == [btn("back_settings", loc)]
        suggest_kb = watch_suggest_keyboard(loc, offer_create_alerts=True)
        cbs = [
            (btn.callback_data or "")
            for row in suggest_kb.inline_keyboard
            for btn in row
        ]
        assert "watch:create_alerts" in cbs
        assert "watch:again" in cbs
        assert watch_suggest_keyboard(loc).inline_keyboard[0][0].callback_data == (
            "watch:again"
        )
        admin_kb = admin_menu(loc).keyboard
        assert [[b.text for b in row] for row in admin_kb] == [
            [btn("broadcast", loc), btn("stats", loc)],
            [btn("reload_locales", loc), btn("admin_withdrawals", loc)],
            [btn("demo", loc)],
            [btn("back", loc)],
        ]
        assert tr("locales_reloaded", loc, summary="en=1")
        assert tr("locales_reload_failed", loc, error="x")
        from i18n import broadcast_menu

        broadcast_kb = broadcast_menu(loc).keyboard
        assert [[b.text for b in row] for row in broadcast_kb] == [
            [btn("broadcast_new", loc), btn("scheduled_broadcasts", loc)],
            [btn("sent_broadcasts", loc), btn("back", loc)],
        ]
        admin_btns = [b.text for row in admin_kb for b in row]
        assert btn("create_schedule", loc) not in admin_btns
        dur_kb = stream_schedule_duration_keyboard(loc)
        assert any(
            (btn.callback_data or "").startswith("stream_sched:duration:")
            for row in dur_kb.inline_keyboard
            for btn in row
        )
    from i18n import reload_strings

    before_stats = tr("btn_stats", "en")
    counts = reload_strings()
    assert counts["en"] > 0 and counts["ru"] > 0
    assert tr("btn_stats", "en") == before_stats
    html_ru = _html_page(
        tr("oauth_web_done_title", "ru"),
        tr("oauth_web_done_body", "ru"),
    ).decode()
    assert "Готово" in html_ru
    assert "Telegram" in html_ru
    html_en = _html_page(
        tr("oauth_web_done_title", "en"),
        tr("oauth_web_done_body", "en"),
    ).decode()
    assert "Done" in html_en
    # Threading health server: a hung client must not block /health.
    import socket
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from health import (
        _HealthHandler,
        _http_rate_limit_allow,
        evaluate_component_health,
        evaluate_health,
        mark_ready,
        note_check_streams_ok,
        register_health_probes,
        reset_http_rate_limits_for_tests,
    )
    from health_probes import clear_probe_cache_for_tests

    reset_http_rate_limits_for_tests()
    assert _http_rate_limit_allow("t:ip", limit=2, window_sec=60.0)
    assert _http_rate_limit_allow("t:ip", limit=2, window_sec=60.0)
    assert not _http_rate_limit_allow("t:ip", limit=2, window_sec=60.0)
    reset_http_rate_limits_for_tests()

    clear_probe_cache_for_tests()
    assert evaluate_component_health("nope") == (404, b"unknown")
    register_health_probes(db_ping=lambda: True, db=None)
    mark_ready()
    note_check_streams_ok()
    clear_probe_cache_for_tests()
    assert evaluate_component_health("db") == (200, b"ok")
    assert evaluate_health() == (200, b"ok")
    register_health_probes(db_ping=lambda: False, db=None)
    clear_probe_cache_for_tests()
    assert evaluate_component_health("db") == (503, b"db")
    register_health_probes(db_ping=lambda: True, db=None)
    clear_probe_cache_for_tests()
    assert evaluate_health() == (200, b"ok")
    import health_probes as probes_mod
    from unittest.mock import patch

    # Optional component fail must not change aggregate /health.
    clear_probe_cache_for_tests()
    with patch.object(probes_mod, "_probe_groq", return_value=(503, b"auth")):
        assert evaluate_component_health("groq") == (503, b"auth")
        assert evaluate_health() == (200, b"ok")
    clear_probe_cache_for_tests()
    with patch.dict("os.environ", {"TWITCH_CLIPS_REFRESH_TOKEN": ""}, clear=False):
        st, body = probes_mod.evaluate_component("clips_oauth")
        assert st == 200 and body == b"n/a"
    clear_probe_cache_for_tests()
    assert probes_mod.evaluate_component("webhook_delivery") == (200, b"ok")
    clear_probe_cache_for_tests()
    with patch("config.MAX_BOT_TOKEN", ""):
        st_max, body_max = probes_mod.evaluate_component("max")
        assert st_max == 200 and body_max == b"n/a"

    # A keyless probe re-measures a failure at the next monitor poll, while a
    # paid quota probe keeps the long failure cache. Success keeps it for both.
    calls: list[int] = []

    def _failing_probe() -> tuple[int, bytes]:
        calls.append(1)
        return 503, b"net"

    def _age_cache_entry(
        name: str, status: int, body: bytes, age: float = 61.0
    ) -> None:
        with probes_mod._CACHE_LOCK:
            probes_mod._CACHE[name] = (
                probes_mod.time.monotonic() - age,
                status,
                body,
            )

    clear_probe_cache_for_tests()
    with patch.object(probes_mod, "_probe_donationalerts", _failing_probe):
        assert evaluate_component_health("donationalerts") == (503, b"net")
        assert evaluate_component_health("donationalerts") == (503, b"net")
        assert len(calls) == 1, "result must be reused inside the poll interval"
        # The entry is stamped when the probe returns, so the next 60 s poll
        # sees 60 s minus the probe duration: the slowest probe, two 12 s
        # connect attempts, leaves 36 s, which must still be stale.
        _age_cache_entry("donationalerts", 503, b"net", 36.0)
        assert evaluate_component_health("donationalerts") == (503, b"net")
        assert len(calls) == 2, "keyless failure must not survive to the next poll"
    clear_probe_cache_for_tests()
    calls.clear()
    with patch.object(probes_mod, "_probe_groq", _failing_probe):
        assert evaluate_component_health("groq") == (503, b"net")
        _age_cache_entry("groq", 503, b"net", 36.0)
        assert evaluate_component_health("groq") == (503, b"net")
        assert len(calls) == 2, "groq failure must not survive to the next poll"
    clear_probe_cache_for_tests()
    calls.clear()
    with patch.object(probes_mod, "_probe_itad", _failing_probe):
        assert evaluate_component_health("itad") == (503, b"net")
        _age_cache_entry("itad", 503, b"net")
        assert evaluate_component_health("itad") == (503, b"net")
        assert len(calls) == 1, "quota API failure must keep the 300s cache"
    clear_probe_cache_for_tests()
    calls.clear()

    def _ok_probe() -> tuple[int, bytes]:
        calls.append(1)
        return 200, b"ok"

    with patch.object(probes_mod, "_probe_donationalerts", _ok_probe):
        assert evaluate_component_health("donationalerts") == (200, b"ok")
        _age_cache_entry("donationalerts", 200, b"ok")
        assert evaluate_component_health("donationalerts") == (200, b"ok")
        assert len(calls) == 1, "keyless success keeps the 300s cache"

    # A single dropped connect is retried before the probe reports failure.
    class _Resp:
        status_code = 401
        text = ""

    class _FakeSession:
        def __init__(self, failures):
            self.failures = failures
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                raise TimeoutError("connect timeout")
            return _Resp()

    import donationalerts as da_mod

    with (
        patch.object(da_mod, "configured", lambda: True),
        patch.object(probes_mod, "_SESSION", _FakeSession(1)),
    ):
        assert probes_mod._probe_donationalerts() == (200, b"ok")

    flaky = _FakeSession(2)
    with (
        patch.object(da_mod, "configured", lambda: True),
        patch.object(probes_mod, "_SESSION", flaky),
    ):
        assert probes_mod._probe_donationalerts() == (503, b"net")
        assert flaky.calls == 2

    # The Telegram probe repeats one dropped connect too, and a second drop
    # still reports the component down.
    class _TelegramResp:
        status_code = 200
        text = ""

        def json(self):
            return {"ok": True}

    class _TelegramSession:
        def __init__(self, failures):
            self.failures = failures
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                raise TimeoutError("read timeout")
            return _TelegramResp()

    import config as config_mod

    telegram_flaky = _TelegramSession(1)
    with (
        patch.object(config_mod, "TELEGRAM_BOT_TOKEN", "123:test"),
        patch.object(probes_mod, "_SESSION", telegram_flaky),
    ):
        assert probes_mod._probe_telegram() == (200, b"ok")
        assert telegram_flaky.calls == 2

    telegram_down = _TelegramSession(2)
    with (
        patch.object(config_mod, "TELEGRAM_BOT_TOKEN", "123:test"),
        patch.object(probes_mod, "_SESSION", telegram_down),
    ):
        assert probes_mod._probe_telegram() == (503, b"net")
        assert telegram_down.calls == 2

    # Bothub repeats one handshake timeout; a sustained outage logs one error,
    # then warnings, then info on recovery.
    import logging

    import requests

    class _BothubResp:
        status_code = 200

    class _BothubSession:
        def __init__(self, failures):
            self.failures = failures
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                if self.calls % 2:
                    raise requests.exceptions.ConnectTimeout("connect timeout")
                raise requests.exceptions.ReadTimeout("read timeout")
            return _BothubResp()

    bothub_records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            bothub_records.append(record)

    capture = _Capture(level=logging.DEBUG)
    probes_mod.logger.addHandler(capture)
    probes_mod._bothub_net_failures = 0
    try:
        with (
            patch.object(config_mod, "BOTHUB_API_KEY", "test"),
            patch.object(config_mod, "BOTHUB_BASE_URL", "https://bothub.test/v1"),
        ):
            bothub_flaky = _BothubSession(1)
            with patch.object(probes_mod, "_SESSION", bothub_flaky):
                assert probes_mod._probe_bothub() == (200, b"ok")
                assert bothub_flaky.calls == 2
            assert [r.levelno for r in bothub_records] == [logging.WARNING]

            bothub_records.clear()
            for _ in range(3):
                bothub_down = _BothubSession(2)
                with patch.object(probes_mod, "_SESSION", bothub_down):
                    assert probes_mod._probe_bothub() == (503, b"net")
                    assert bothub_down.calls == 2
            failures = [r for r in bothub_records if "retrying" not in r.getMessage()]
            assert [r.levelno for r in failures] == [
                logging.ERROR,
                logging.WARNING,
                logging.WARNING,
            ]
            assert all(not r.exc_info for r in bothub_records)

            bothub_records.clear()
            with patch.object(probes_mod, "_SESSION", _BothubSession(0)):
                assert probes_mod._probe_bothub() == (200, b"ok")
            assert [r.levelno for r in bothub_records] == [logging.INFO]
            assert probes_mod._bothub_net_failures == 0
    finally:
        probes_mod.logger.removeHandler(capture)
        probes_mod._bothub_net_failures = 0
    clear_probe_cache_for_tests()

    class _GroqResp:
        status_code = 200

    class _GroqSession:
        def __init__(self, failures):
            self.failures = failures
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                raise requests.exceptions.ConnectTimeout("connect timeout")
            return _GroqResp()

    with patch("config.GROQ_API_KEY", "test"):
        groq_flaky = _GroqSession(1)
        with patch.object(probes_mod, "_SESSION", groq_flaky):
            assert probes_mod._probe_groq() == (200, b"ok")
            assert groq_flaky.calls == 2
        groq_down = _GroqSession(2)
        with patch.object(probes_mod, "_SESSION", groq_down):
            assert probes_mod._probe_groq() == (503, b"net")
            assert groq_down.calls == 2
    clear_probe_cache_for_tests()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    mark_ready()
    note_check_streams_ok()
    hung = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        assert urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=2
        ).read() == b"ok"
        status, body = evaluate_health()
        assert status == 200 and body == b"ok"
        # Public landing, guide, robots, and sitemap are nginx → /opt/twitchbot-site.
        for gone in ("/", "/guide?lang=ru", "/robots.txt", "/sitemap.xml"):
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}{gone}", timeout=2
                )
                raise AssertionError(f"expected bot 404 for {gone}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 404
        clear_probe_cache_for_tests()
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health/c/db", timeout=2
        ) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health/c/nope", timeout=2
            )
            raise AssertionError("expected 404 for unknown component")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        # OAuth path rate limit: health stays unlimited; oauth trips 429.
        import logging

        import health as health_mod

        records: list[logging.LogRecord] = []

        class _Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        collector = _Collect()
        logging.getLogger("health").addHandler(collector)
        saved_webapp_get = health_mod._handle_chat_webapp_get
        saved_oauth_limit = health_mod._HTTP_RL_OAUTH_LIMIT
        try:
            # A crashing route answers 500 and logs method+route; it used to drop the socket.
            def _crashing_route(handler: object) -> bool:
                raise RuntimeError("route failed")

            health_mod._handle_chat_webapp_get = _crashing_route
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/app/chat/api/session", timeout=2
                )
                raise AssertionError("crashing route must answer 500")
            except urllib.error.HTTPError as exc:
                assert exc.code == 500
            finally:
                health_mod._handle_chat_webapp_get = saved_webapp_get
            assert any(
                r.getMessage()
                == "http request failed method=GET route=/app/chat/api/session"
                for r in records
            ), "crashing route left no log record"

            health_mod._HTTP_RL_OAUTH_LIMIT = 2
            reset_http_rate_limits_for_tests()
            records.clear()
            oauth_url = f"http://127.0.0.1:{port}/oauth/twitch/callback?state=x"

            def _oauth_status() -> int:
                try:
                    with urllib.request.urlopen(oauth_url, timeout=2) as resp:
                        return resp.status
                except urllib.error.HTTPError as exc:
                    return exc.code

            assert _oauth_status() == 400
            assert _oauth_status() == 400
            records.clear()
            assert _oauth_status() == 429
            assert any(
                "http rate limit shed kind=oauth" in r.getMessage() for r in records
            ), "shed request left no log record"
        finally:
            health_mod._handle_chat_webapp_get = saved_webapp_get
            health_mod._HTTP_RL_OAUTH_LIMIT = saved_oauth_limit
            logging.getLogger("health").removeHandler(collector)
            reset_http_rate_limits_for_tests()
    finally:
        hung.close()
        httpd.shutdown()
    title_ru = preview_stream_title("ru", "Elden Ring")
    assert "Elden Ring" in title_ru
    assert "Тестовый" not in title_ru
    title_en = preview_stream_title("en", "Elden Ring")
    assert "Elden Ring" in title_en
    assert "Test stream" not in title_en

    state: dict[str, bool] = {}
    assert live_transitions(state, ["1", "2"], {"1": {}}, primed=False) == ([], [])
    assert state == {"1": True, "2": False}
    assert live_transitions(state, ["1", "2"], {"1": {}}, primed=True) == ([], [])
    assert live_transitions(state, ["1", "2"], {"1": {}, "2": {}}, primed=True) == (
        ["2"],
        [],
    )
    assert state["2"] is True
    assert live_transitions(state, ["1", "2"], {}, primed=True) == ([], ["1", "2"])
    assert state == {"1": False, "2": False}
    assert live_transitions(state, ["1"], {"1": {}}, primed=True) == (["1"], [])
    assert live_transitions(state, ["1"], {}, primed=True) == ([], ["1"])
    assert state["1"] is False

    from handlers.notifications import (
        apply_stream_poll_snapshot,
        build_stream_poll_snapshot,
        stream_id_restart_uids,
    )

    # Restored primed state: already-live stays quiet (no spam after deploy).
    restored: dict = {}
    assert apply_stream_poll_snapshot(
        restored,
        {
            "last_live": {"1": True, "2": False},
            "last_stream_ids": {"1": "sid-a"},
            "last_games": {"1": "509658"},
            "last_game_names": {"1": "Just Chatting"},
            "last_streams": {"1": {"id": "sid-a", "user_login": "a"}},
        },
    )
    assert restored["last_live_primed"] is True
    assert live_transitions(
        restored["last_live"], ["1", "2"], {"1": {"id": "sid-a"}}, primed=True
    ) == ([], [])
    assert stream_id_restart_uids(
        primed=True,
        live_streams={"1": {"id": "sid-b"}},
        last_stream_ids=restored["last_stream_ids"],
        went_live=[],
    ) == ["1"]
    assert stream_id_restart_uids(
        primed=True,
        live_streams={"1": {"id": "sid-a"}},
        last_stream_ids={"1": "sid-a"},
        went_live=[],
    ) == []
    # Offline → live after restore: went_live fires (stream during downtime).
    assert live_transitions(
        restored["last_live"], ["2"], {"2": {"id": "new"}}, primed=True
    ) == (["2"], [])

    from handlers.notifications import schedule_delayed_live_notification

    class _FakeJobQueue:
        def __init__(self) -> None:
            self.jobs: dict[str, list[object]] = {}
            self.calls: list[dict] = []

        def get_jobs_by_name(self, name: str):
            return tuple(self.jobs.get(name, ()))

        def run_once(self, callback, when, data=None, name=None, job_kwargs=None):
            self.calls.append(
                {
                    "callback": callback,
                    "when": when,
                    "data": data,
                    "name": name,
                    "job_kwargs": job_kwargs,
                }
            )
            self.jobs.setdefault(name, []).append(object())

    jq = _FakeJobQueue()
    assert schedule_delayed_live_notification(
        jq, sub_id=269, stream_id="sid-1", delay_minutes=40
    )
    assert len(jq.calls) == 1
    assert jq.calls[0]["data"]["stream_id"] == "sid-1"
    assert jq.calls[0]["when"] == 40 * 60
    jk = jq.calls[0]["job_kwargs"] or {}
    assert jk.get("id") == "delay_269"
    assert int(jk.get("misfire_grace_time") or 0) >= 40 * 60
    # Further stream_id changes before first send must not arm another delay.
    assert not schedule_delayed_live_notification(
        jq, sub_id=269, stream_id="sid-2", delay_minutes=40
    )
    assert not schedule_delayed_live_notification(
        jq, sub_id=269, stream_id="sid-3", delay_minutes=40
    )
    assert len(jq.calls) == 1

    # Persist + restore across "restart" (empty job queue, row still in DB).
    from handlers.notifications import (
        ALERT_JOB_LIVE,
        restore_pending_alert_jobs,
        schedule_alert_run_once,
    )
    from db.sqlite import SqliteDatabase

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "pending_alerts.db")
        jq2 = _FakeJobQueue()
        schedule_alert_run_once(
            jq2,
            lambda ctx: None,
            when=600,
            data={"sub_id": 42, "stream_id": "s1"},
            name="delay_42",
            db=db,
            kind=ALERT_JOB_LIVE,
        )
        assert db.has_pending_alert_job("delay_42")
        rows = db.list_pending_alert_jobs()
        assert len(rows) == 1 and rows[0].sub_id == 42
        # Simulate restart: new empty queue, restore from DB.
        jq3 = _FakeJobQueue()

        class _App:
            bot_data = {"db": db}
            job_queue = jq3

        n = restore_pending_alert_jobs(_App())  # type: ignore[arg-type]
        assert n == 1
        assert len(jq3.calls) == 1
        assert jq3.calls[0]["name"] == "delay_42"
        assert jq3.calls[0]["data"]["stream_id"] == "s1"
        db.delete_pending_alert_job("delay_42")
        assert not db.has_pending_alert_job("delay_42")

    with tempfile.TemporaryDirectory() as tmp:
        from db import open_database

        snap_db = open_database(Path(tmp) / "poll_snap.db", None)
        restored["stream_preview_refresh_at"] = {42: 1_700_000_000.5}
        payload = build_stream_poll_snapshot(restored)
        assert payload["stream_preview_refresh_at"]["42"] == 1_700_000_000.5
        snap_db.set_stream_poll_snapshot(payload)
        loaded = snap_db.get_stream_poll_snapshot()
        assert loaded is not None
        roundtrip: dict = {}
        assert apply_stream_poll_snapshot(roundtrip, loaded)
        assert roundtrip["last_live"] == restored["last_live"]
        assert roundtrip["last_stream_ids"] == restored["last_stream_ids"]
        assert roundtrip["last_streams"]["1"]["user_login"] == "a"
        assert roundtrip["stream_preview_refresh_at"] == {42: 1_700_000_000.5}
        assert apply_stream_poll_snapshot({}, None) is False
        empty_bd: dict = {"stream_preview_refresh_at": {1: 1.0}}
        assert apply_stream_poll_snapshot(empty_bd, None) is False
        assert empty_bd.get("stream_preview_refresh_at") == {}

    # After restart: restored live map + refresh_at → preview job still sees the stream.
    from handlers.stream_preview import (
        live_streams_from_poll_snapshot as _live_from_snap,
        preview_active_twitch_user_ids as _preview_uids,
    )

    restarted_bd = {
        "last_live": {"9": True, "8": False},
        "last_streams": {
            "9": {"user_login": "stilllive", "thumbnail_url": "https://t/{width}x{height}.jpg"}
        },
        "stream_preview_refresh_at": {77: 1_700_000_100.0},
    }
    assert _live_from_snap(restarted_bd)["9"]["user_login"] == "stilllive"
    assert _live_from_snap(restarted_bd)["9"]["user_id"] == "9"
    assert apply_stream_poll_snapshot(
        {},
        {
            "last_live": restarted_bd["last_live"],
            "last_streams": restarted_bd["last_streams"],
            "stream_preview_refresh_at": {"77": 1_700_000_100.0},
        },
    )
    # Empty poll maps: Helix fallback helper still finds tracked preview mids.
    class _PreviewDb:
        def get_unique_twitch_user_ids(self):
            return ["9", "8"]

        def get_premium_status(self, user_id: int):
            from premium import PremiumStatus

            return PremiumStatus(
                permanent=True,
                stars_until=0,
                stars_charge_id="",
                stars_canceled=False,
                twitch_active=False,
                twitch_user_id="",
            )

        def is_premium_channel_login(self, login: str) -> bool:
            return False

        def get_enabled_by_twitch_user_id(self, uid: str):
            from types import SimpleNamespace
            from twitch import STREAM_PREVIEW_IMAGE_ID

            if uid != "9":
                return []
            return [
                SimpleNamespace(
                    owner_id=1,
                    last_message_id=55,
                    image_file_id=STREAM_PREVIEW_IMAGE_ID,
                    twitch_username="stilllive",
                )
            ]

    assert _preview_uids(_PreviewDb()) == ["9"]

    assert needs_live_game_recheck("", 0) is True
    assert needs_live_game_recheck("   ", 0) is True
    assert needs_live_game_recheck("Just Chatting", 0) is False
    assert needs_live_game_recheck("", 5) is False
    from handlers.notifications import LIVE_GAME_RECHECK_COVER_ATTEMPTS

    assert LIVE_GAME_RECHECK_COVER_ATTEMPTS >= 2
    from types import SimpleNamespace

    from handlers.notifications import LIVE_TITLE_RECHECK_ATTEMPTS, _live_title_pending

    assert LIVE_TITLE_RECHECK_ATTEMPTS >= 2
    _title_sub = SimpleNamespace(message_template="{name}\n{url}")
    assert _live_title_pending(_title_sub, "") is True
    assert _live_title_pending(_title_sub, "   ") is True
    assert _live_title_pending(_title_sub, "Real title") is False
    assert (
        _live_title_pending(
            SimpleNamespace(message_template="{game} only"), ""
        )
        is False
    )
    assert (
        _live_title_pending(
            SimpleNamespace(
                message_template="{name}",
                manual_template=True,
                manual_alert_text="fixed text",
                manual_alert_stream_id="",
            ),
            "",
            "123",
        )
        is False
    )
    fallback = game_cover_fallback_photo_bytes()
    assert fallback and fallback[:2] == b"\xff\xd8"
    assert SCHEDULE_CHECK_INTERVAL >= 60

    from db.models import (
        CATEGORY_FILTER_MAX,
        CATEGORY_PICK_PAGE_SIZE,
        CATEGORY_SEARCH_LIMIT,
        category_filter_allows,
        dump_category_filter,
        has_category_filter,
        parse_category_filter,
    )
    from handlers.notifications import (
        _should_skip_category_filter,
        _wants_category_change_alert,
    )
    from i18n import category_filter_pick_keyboard
    from search_normalize import rank_twitch_category_hits
    from types import SimpleNamespace

    assert CATEGORY_FILTER_MAX == 5
    assert CATEGORY_SEARCH_LIMIT == 100
    assert CATEGORY_PICK_PAGE_SIZE == 5
    assert parse_category_filter("") == []
    assert parse_category_filter("not-json") == []
    dumped = dump_category_filter(
        [{"id": "509658", "name": "Just Chatting"}, {"id": "509658", "name": "dup"}]
    )
    assert parse_category_filter(dumped) == [
        {"id": "509658", "name": "Just Chatting"}
    ]
    multi = dump_category_filter(
        [
            {"id": "1", "name": "A"},
            {"id": "2", "name": "B"},
            {"id": "3", "name": "C"},
        ]
    )
    assert len(parse_category_filter(multi)) == 3
    empty_sub = SimpleNamespace(category_filter="", notify_on_live=True, notify_on_category_change=False)
    filtered = SimpleNamespace(
        category_filter=multi, notify_on_live=True, notify_on_category_change=False
    )
    cat_only = SimpleNamespace(
        category_filter="", notify_on_live=False, notify_on_category_change=True
    )
    assert category_filter_allows(empty_sub, "999") is True
    assert category_filter_allows(filtered, "2") is True
    assert category_filter_allows(filtered, "9") is False
    assert category_filter_allows(filtered, "") is False
    assert has_category_filter(filtered) is True
    assert has_category_filter(empty_sub) is False
    assert _should_skip_category_filter(filtered, "9") is True
    assert _should_skip_category_filter(filtered, "1") is False
    assert _wants_category_change_alert(filtered) is True
    assert _wants_category_change_alert(empty_sub) is False
    assert _wants_category_change_alert(cat_only) is True

    # Keep ranked pool (not A-Z top-5) so "The Sims" survives Sims search.
    sims_raw = [
        {"id": "1", "name": "Animal Crossing"},
        {"id": "2", "name": "Fall Guys"},
        {"id": "3", "name": "Fortnite"},
        {"id": "4", "name": "Minecraft"},
        {"id": "5", "name": "Roblox"},
        {"id": "6", "name": "Sims FreePlay"},
        {"id": "7", "name": "Sims 4"},
        {"id": "8", "name": "Sims Medieval"},
        {"id": "9", "name": "The Sims"},
        {"id": "10", "name": "The Sims 4"},
        {"id": "11", "name": "Zelda"},
    ]
    sims_hits = rank_twitch_category_hits(
        sims_raw, "Sims", limit=CATEGORY_SEARCH_LIMIT
    )
    sims_names = [h["name"] for h in sims_hits]
    assert "The Sims" in sims_names
    assert sims_names.index("The Sims") < 5
    kb = category_filter_pick_keyboard(
        "en", sims_hits, page=0, page_size=CATEGORY_PICK_PAGE_SIZE
    )
    assert any(
        (b.callback_data or "").startswith("catfilt:page:")
        for row in kb.inline_keyboard
        for b in row
    )
    assert any(
        "The Sims" == (b.text or "") for row in kb.inline_keyboard for b in row
    )

    games: dict[str, str] = {}
    names: dict[str, str] = {}
    streams = {"1": {"game_id": "111", "game_name": "Just Chatting"}}
    assert category_change_events(
        games, ["1"], streams, primed=False, last_game_names=names
    ) == []
    assert games == {"1": "111"}
    assert names == {"1": "Just Chatting"}
    assert category_change_events(
        games, ["1"], streams, primed=True, last_game_names=names
    ) == []
    streams = {"1": {"game_id": "222", "game_name": "VALORANT"}}
    assert category_change_events(
        games, ["1"], streams, primed=True, last_game_names=names
    ) == ["1"]
    assert games["1"] == "222"
    assert names["1"] == "VALORANT"
    assert category_change_events(
        games, ["1"], {}, primed=True, last_game_names=names
    ) == []
    assert "1" not in games
    assert "1" not in names
    streams = {"1": {"game_id": "222", "game_name": "VALORANT"}}
    assert category_change_events(
        games, ["1"], streams, primed=True, last_game_names=names
    ) == []
    assert games["1"] == "222"
    assert end_cover_stream(game_id="509658", game_name="Just Chatting") == {
        "game_id": "509658",
        "game_name": "Just Chatting",
    }
    assert end_cover_stream(game_id="", game_name="") is None
    assert end_cover_stream(game_id="", game_name="—") is None
    assert end_cover_stream(game_id="1", game_name="") == {
        "game_id": "1",
        "game_name": "",
    }

    assert find_placeholder_typos("{username} {game} {name}") == []
    assert find_placeholder_typos("{url}") == []
    assert find_placeholder_typos("{twitch_url}") == [("{twitch_url}", "{url}")]
    assert find_placeholder_typos("{game)") == [("{game)", "{game}")]
    assert find_placeholder_typos("(game}") == [("(game}", "{game}")]
    assert find_placeholder_typos("{Game}") == [("{Game}", "{game}")]
    assert find_placeholder_typos("{gama}") == [("{gama}", "{game}")]
    assert find_placeholder_typos("{user_name}") == [("{user_name}", "{username}")]
    assert ("{nam}", "{name}") in find_placeholder_typos("hi {nam}!")
    assert find_placeholder_typos("Play (game) tonight") == []
    assert find_placeholder_typos("{username} is live, {game)") == [("{game)", "{game}")]
    assert find_placeholder_typos("{ game }") == [("{ game }", "{game}")]
    assert find_placeholder_typos("{title}") == [("{title}", "{name}")]
    assert find_placeholder_typos("{game_name)") == [("{game_name)", "{game}")]
    assert fix_placeholder_typos("{game)") == "{game}"
    assert (
        fix_placeholder_typos("gold_apple в эфире! Категория: {game)")
        == "gold_apple в эфире! Категория: {game}"
    )
    assert fix_placeholder_typos("{username} {Game} {title}") == "{username} {game} {name}"

    snap = stream_end_snapshot(
        {
            "user_login": "foo",
            "game_id": "509658",
            "game_name": "Just Chatting",
            "title": "Test stream",
            "viewer_count": 42,
            "started_at": "2026-01-01T12:00:00Z",
            "id": "stream-1",
            "tags": ["en", "fps"],
        }
    )
    assert snap and snap["title"] == "Test stream" and snap["viewer_count"] == 42
    assert stream_end_snapshot({}) is None
    acc1 = accumulate_viewer_stats(None, snap)
    assert acc1["viewer_avg"] == 42 and acc1["viewer_peak"] == 42
    acc2 = accumulate_viewer_stats(
        acc1,
        {**snap, "viewer_count": 10},
    )
    assert acc2["viewer_avg"] == 26 and acc2["viewer_peak"] == 42
    acc3 = accumulate_viewer_stats(
        acc2,
        {**snap, "viewer_count": 20},
    )
    assert acc3["viewer_avg"] == 24 and acc3["viewer_peak"] == 42
    # New stream id resets running stats.
    reset = accumulate_viewer_stats(
        acc3,
        {**snap, "id": "other", "viewer_count": 5},
    )
    assert reset["viewer_avg"] == 5 and reset["viewer_peak"] == 5
    assert (
        render_template(
            "{viewer_avg}/{viewer_peak}",
            "x",
            stream=acc3,
        )
        == "24/42"
    )
    last_streams = {
        "1": snap,
    }
    offline = _offline_end_stream(
        "1",
        last_streams=last_streams,
        last_games={},
        last_game_names={},
    )
    assert offline and offline["title"] == "Test stream"
    fallback = _offline_end_stream(
        "2",
        last_streams={},
        last_games={"2": "111"},
        last_game_names={"2": "VALORANT"},
    )
    assert fallback == {"game_id": "111", "game_name": "VALORANT"}
    class _Sub:
        twitch_username = "fallback_user"
    user, game, title, extra = _end_alert_template_args(
        _Sub(),
        {
            "user_login": "foo",
            "game_name": "Just Chatting",
            "title": "My title",
            "started_at": "2026-01-01T00:00:00Z",
            "ended_at": "2026-01-01T02:05:00Z",
        },
        "ru",
    )
    assert user == "foo" and game == "Just Chatting" and title == "My title"
    assert extra == {"minutes": "125", "duration": "2 часа 5 минут"}
    assert (
        render_template(
            "ended after {duration} ({minutes})",
            "foo",
            extra=extra,
        )
        == "ended after 2 часа 5 минут (125)"
    )
    from end_stream_stats import (
        end_stream_stats_block,
        strip_end_stream_stats,
        with_end_stream_stats,
    )

    twitch_block = end_stream_stats_block("ru", "twitch")
    assert "{duration}" in twitch_block and "{minutes}" in twitch_block
    assert "{viewer_peak}" in twitch_block and "{viewer_avg}" in twitch_block
    assert "{viewer_count}" in twitch_block
    yt_block = end_stream_stats_block("en", "youtube")
    assert "{viewer_count}" in yt_block
    assert "{viewer_peak}" not in yt_block and "{viewer_avg}" not in yt_block
    tiktok_block = end_stream_stats_block("en", "tiktok")
    assert "{duration}" in tiktok_block and "{viewer_count}" not in tiktok_block
    merged = with_end_stream_stats("bye {username}", "ru", "twitch")
    assert merged.startswith("bye {username}") and twitch_block in merged
    assert with_end_stream_stats(merged, "ru", "twitch") == merged
    assert strip_end_stream_stats(merged, "twitch") == "bye {username}"
    for loc in SUPPORTED_LOCALES:
        assert tr("end_stream_stats_label", loc)
        assert tr("end_stream_stats_hint", loc)
    assert format_duration_hm(1, "ru") == "1 минута"
    assert format_duration_hm(2, "ru") == "2 минуты"
    assert format_duration_hm(5, "ru") == "5 минут"
    assert format_duration_hm(21, "ru") == "21 минута"
    assert format_duration_hm(22, "ru") == "22 минуты"
    assert format_duration_hm(60, "ru") == "1 час"
    assert format_duration_hm(61, "ru") == "1 час 1 минута"
    assert format_duration_hm(125, "en") == "2 hours 5 minutes"
    assert format_duration_hm(1, "en") == "1 minute"
    assert format_duration_hm(60, "en") == "1 hour"
    assert stream_duration_minutes(
        {
            "started_at": "2026-01-01T00:00:00Z",
            "ended_at": "2026-01-01T00:45:00Z",
        }
    ) == "45"
    assert stream_duration_minutes(None) == "—"
    assert normalize_ignore_keywords("foo, bar , baz") == "foo, bar, baz"
    assert normalize_ignore_keywords("foo, Foo, BAR, bar, baz") == "foo, BAR, baz"
    assert normalize_ignore_keywords("") == ""
    assert merge_ignore_keywords("foo", "bar, baz") == "foo, bar, baz"
    assert merge_ignore_keywords("foo, bar", "FOO, baz") == "foo, bar, baz"
    assert merge_ignore_keywords("foo", "") == "foo"
    assert merge_ignore_keywords("", "") == ""
    assert should_ignore_stream("chatting", "Just Chatting", "Playing games")
    assert should_ignore_stream("foo", "Foo Bar", "Playing games")
    assert should_ignore_stream("stream", "Just Chatting", "My Foo stream")
    assert not should_ignore_stream("foo, bar", "Just Chatting", "Playing games")
    assert not should_ignore_stream("", "Just Chatting", "Foo")
    assert should_ignore_stream(r"just.?chatting", "Just Chatting", "Playing games")
    assert should_ignore_stream(r"foo|bar", "Just Chatting", "My bar stream")
    assert should_ignore_stream(r"^Just", "Just Chatting", "Playing games")
    assert not should_ignore_stream(r"^Chatting", "Just Chatting", "Playing games")
    assert should_ignore_stream("(unclosed", "foo (unclosed bar", "title")  # invalid re → literal

    from twitch import (
        parse_ignore_igdb_entries,
        should_ignore_igdb_categories,
    )

    assert parse_ignore_igdb_entries("[]") == []
    assert parse_ignore_igdb_entries('[{"kind":"genre","id":12,"name":"RPG"}]') == [
        {"kind": "genre", "id": 12, "name": "RPG"}
    ]
    assert should_ignore_igdb_categories(
        {"genres": [12], "game_modes": [], "developers": [], "publishers": []},
        [{"kind": "genre", "id": 12, "name": "RPG"}],
    )
    assert not should_ignore_igdb_categories(
        {"genres": [1], "game_modes": [], "developers": [], "publishers": []},
        [{"kind": "genre", "id": 12, "name": "RPG"}],
    )
    assert should_ignore_igdb_categories(
        {"genres": [], "game_modes": [], "developers": [7], "publishers": []},
        [{"kind": "developer", "id": 7, "name": "CDPR"}],
    )
    # fail-open: no meta / empty → do not ignore
    assert not should_ignore_igdb_categories(None, [{"kind": "genre", "id": 12, "name": "RPG"}])
    assert not should_ignore_igdb_categories(
        {"genres": [12], "game_modes": [], "developers": [], "publishers": []},
        [],
    )
    # Local IGDB dumps: search + parsers (no live Apicalypse for companies/genres).
    from igdb_dumps import (
        _parse_long_array,
        _row_external_twitch,
        _row_games,
        igdb_image_url,
        needed_endpoints,
    )
    import inspect

    from db.postgres import PostgresDatabase

    # Concurrent queries use a small connection pool — never one global lock
    # held across a PG wait (that froze Telegram handlers during IGDB merge).
    # Long rewrites use _bulk_conn so they do not occupy a pool slot for minutes.
    assert "_acquire" in inspect.getsource(PostgresDatabase)
    assert "pool_size" in inspect.getsource(PostgresDatabase.__init__)
    _conn_src = inspect.getsource(PostgresDatabase._conn)
    assert "self._lock" not in _conn_src
    assert "_bulk_conn" in inspect.getsource(PostgresDatabase.igdb_replace_rows)
    assert "_bulk_conn" in inspect.getsource(
        PostgresDatabase.replace_follow_monitor_followers
    )
    assert "_bulk_conn" in inspect.getsource(
        PostgresDatabase.replace_giveaways_catalog
    )
    assert "_bulk_conn" in inspect.getsource(PostgresDatabase)
    assert "ON CONFLICT" in inspect.getsource(PostgresDatabase.igdb_replace_rows)
    assert "DELETE FROM" in inspect.getsource(PostgresDatabase.igdb_replace_rows)
    # steam_uid is TEXT (like twitch_uid); BIGINT temp PK caused Postgres
    # "bigint = text" on DELETE during external_games sync.
    _pg_replace = inspect.getsource(PostgresDatabase.igdb_replace_rows)
    assert 'pk0 in ("twitch_uid", "steam_uid")' in _pg_replace
    from db.sqlite import SqliteDatabase

    _sq_replace = inspect.getsource(SqliteDatabase.igdb_replace_rows)
    assert 'pk0 in ("twitch_uid", "steam_uid")' in _sq_replace

    assert _parse_long_array("{5,12}") == "5,12"
    assert _parse_long_array("{}") == ""
    assert _row_games(
        {
            "id": "1",
            "name": "Test",
            "version_parent": "",
            "first_release_date": "",
            "total_rating_count": "3",
            "genres": "{12}",
            "game_modes": "{2}",
            "cover": "9",
            "summary": "A test game.",
            "slug": "test",
        }
    ) == (1, "Test", None, None, 3, "12", "2", 9, "A test game.", "test")
    assert _row_external_twitch(
        {
            "uid": "509658",
            "game": "123",
            "external_game_source": "14",
            "category": "",
            "url": "",
        }
    ) == ("509658", 123)
    assert _row_external_twitch(
        {
            "uid": "1",
            "game": "2",
            "external_game_source": "1",
            "category": "1",
            "url": "",
        }
    ) is None
    from igdb_dumps import _row_external_steam

    assert _row_external_steam(
        {
            "uid": "570",
            "game": "123",
            "external_game_source": "1",
            "category": "",
            "url": "",
        }
    ) == ("570", 123)
    assert _row_external_steam(
        {
            "uid": "509658",
            "game": "123",
            "external_game_source": "14",
            "category": "14",
            "url": "",
        }
    ) is None
    assert "cover_big" in igdb_image_url("co9l15")

    from db import open_database

    with tempfile.TemporaryDirectory() as tmp:
        db = open_database(Path(tmp) / "igdb_test.db", None)
        assert needed_endpoints(db) == {
            "games",
            "companies",
            "genres",
            "game_modes",
            "external_games",
            "involved_companies",
            "covers",
            "artworks",
            "release_dates",
            "platforms",
        }
        db.upsert_user(42)
        assert "games" in needed_endpoints(db)
        assert "covers" in needed_endpoints(db)
        assert "companies" in needed_endpoints(db)
        assert "genres" in needed_endpoints(db)
        assert "game_modes" in needed_endpoints(db)
        assert "involved_companies" in needed_endpoints(db)
        db.igdb_replace_rows(
            "igdb_genres",
            ("id", "name"),
            [[(12, "Role-playing (RPG)"), (5, "Shooter")]],
        )
        db.igdb_replace_rows(
            "igdb_companies",
            ("id", "name"),
            [[(7, "Nintendo")]],
        )
        db.igdb_replace_rows(
            "igdb_game_modes",
            ("id", "name"),
            [[(2, "Multiplayer")]],
        )
        hit = db.igdb_search_by_name("igdb_genres", "RPG", limit=5)
        assert hit and hit[0]["name"] == "Role-playing (RPG)"
        client = TwitchClient()
        client.bind_igdb_db(db)
        found = client.igdb_search_ignore_entities("Nintendo")
        kinds = {x["kind"] for x in found}
        assert "developer" in kinds and "publisher" in kinds
        db.igdb_replace_rows(
            "igdb_external_twitch",
            ("twitch_uid", "game_id"),
            [[("509658", 99)]],
        )
        db.igdb_replace_rows(
            "igdb_games",
            (
                "id",
                "name",
                "version_parent",
                "first_release_date",
                "total_rating_count",
                "genres",
                "game_modes",
                "cover_id",
                "summary",
                "slug",
            ),
            [
                [
                    (
                        99,
                        "Just Chatting",
                        None,
                        None,
                        0,
                        "12",
                        "2",
                        1,
                        "Hang out and get lost with close friends in a big world.",
                        "just-chatting",
                    )
                ]
            ],
        )
        db.igdb_replace_rows(
            "igdb_external_steam",
            ("steam_uid", "game_id"),
            [[("570", 99)]],
        )
        db.igdb_replace_rows(
            "igdb_covers",
            ("id", "game_id", "image_id"),
            [[(1, 99, "co_test")]],
        )
        db.igdb_replace_rows(
            "igdb_involved",
            ("game_id", "company_id", "is_developer", "is_publisher"),
            [[(99, 7, 1, 0)]],
        )
        meta = client.igdb_game_meta_for_twitch_category("509658")
        assert meta and 12 in meta["genres"] and 7 in meta["developers"]
        assert db.igdb_cover_image_id_for_twitch("509658") == "co_test"
        assert "co_test" in (client.resolve_box_art_url(game_id="509658") or "")
        assert "Hang out" in (db.igdb_summary_for_twitch("509658") or "")
        links = db.igdb_store_links_for_twitch("509658")
        assert links["slug"] == "just-chatting" and links["steam_app_id"] == "570"
        desc = render_template(
            "{game_description}",
            "x",
            stream={"game_id": "509658"},
            twitch=client,
            lang="en",
        )
        assert "Community chat" in desc
        assert "Hang out" not in desc
        linked = render_template(
            "{game_igdb} / {game_steam}",
            "x",
            game="Just Chatting",
            stream={"game_id": "509658"},
            twitch=client,
            escape_html=True,
        )
        assert 'href="https://www.igdb.com/games/just-chatting"' in linked
        assert 'href="https://store.steampowered.com/app/570"' in linked
        assert "Just Chatting" in linked
        assert template_uses_html("{game_igdb}")
        assert template_uses_html("{game_steam}")
        assert template_uses_html("{gaugedb}")
        assert find_placeholder_typos("{game_descriotion}") == [
            ("{game_descriotion}", "{game_description}")
        ]
        assert (
            fix_placeholder_typos("{game_descriotion}") == "{game_description}"
        )
        assert find_placeholder_typos("{gameigdb}") == [("{gameigdb}", "{game_igdb}")]
        assert find_placeholder_typos("{gamesteam}") == [
            ("{gamesteam}", "{game_steam}")
        ]
        assert find_placeholder_typos("{steamprice}") == [
            ("{steamprice}", "{steam_price}")
        ]
        from unittest.mock import patch

        import gaugedb as gaugedb_mod

        fake_summary = {
            "name": "Dota 2",
            "url": "https://gaugedb.com/app/570/dota-2",
            "players": {"current": 1000, "recordedPeak": 2000},
            "price": {
                "status": "priced",
                "currency": "RUB",
                "current": 44500,
                "initial": 44500,
                "discountPercent": 0,
                "amountDivisor": 100,
            },
        }
        with patch.object(gaugedb_mod, "api_configured", return_value=True), patch.object(
            gaugedb_mod, "get_app_summary", return_value=fake_summary
        ):
            gdb = render_template(
                "{steam_price} | {steam_players} | {gaugedb}",
                "x",
                game="Dota 2",
                stream={"game_id": "509658"},
                twitch=client,
                escape_html=True,
                lang="ru",
            )
        assert "445" in gdb or "₽" in gdb
        assert "1000" in gdb.replace(" ", "")
        assert 'href="https://gaugedb.com/app/570/dota-2"' in gdb

        # Merge: update existing, add new, delete missing (no full wipe).
        db.igdb_replace_rows(
            "igdb_genres",
            ("id", "name"),
            [[(12, "Role-playing (RPG)"), (5, "Shooter")]],
        )
        assert db.igdb_table_count("igdb_genres") == 2
        db.igdb_replace_rows(
            "igdb_genres",
            ("id", "name"),
            [[(12, "RPG"), (9, "Puzzle")]],
        )
        assert db.igdb_table_count("igdb_genres") == 2
        hit_rpg = db.igdb_search_by_name("igdb_genres", "RPG", limit=5)
        assert any(h["id"] == 12 and h["name"] == "RPG" for h in hit_rpg)
        hit_puzzle = db.igdb_search_by_name("igdb_genres", "Puzzle", limit=5)
        assert any(h["id"] == 9 for h in hit_puzzle)
        hit_shooter = db.igdb_search_by_name("igdb_genres", "Shooter", limit=5)
        assert not any(h["id"] == 5 for h in hit_shooter)

        # Unchanged dump_updated_at → skip download/merge.
        from igdb_dumps import sync_endpoint
        from unittest.mock import MagicMock, patch

        db.igdb_set_dump_state("genres", 1_700_000_000, db.igdb_table_count("igdb_genres"))
        before_genres = db.igdb_table_count("igdb_genres")
        twitch_mock = MagicMock()
        twitch_mock._igdb_headers.return_value = {
            "Client-ID": "x",
            "Authorization": "Bearer y",
        }
        with patch(
            "igdb_dumps._http_json",
            return_value={
                "s3_url": "https://example.invalid/genres.csv",
                "updated_at": 1_700_000_000,
            },
        ), patch("igdb_dumps._download") as download_mock:
            rows = sync_endpoint(db, twitch_mock, "genres")
            download_mock.assert_not_called()
        assert rows == before_genres
        assert db.igdb_table_count("igdb_genres") == before_genres

    assert _parse_watch_viewers("100") == (100, None)
    assert _parse_watch_viewers("100-500") == (100, 500)
    assert _parse_watch_viewers("500-100") == (100, 500)
    assert _parse_watch_viewers("nope") is None
    streams = [
        {"user_id": "1", "viewer_count": 10, "is_mature": False, "tags": ["English"]},
        {"user_id": "2", "viewer_count": 200, "is_mature": True, "tags": ["English", "fps"]},
        {"user_id": "3", "viewer_count": 50, "is_mature": False, "tags": ["English", "fps"]},
        {"user_id": "1", "viewer_count": 99, "is_mature": False, "tags": ["Русский"]},
    ]
    filtered = filter_streams_for_watch(
        streams, min_viewers=20, max_viewers=100, exclude_mature=True
    )
    assert [s["user_id"] for s in filtered] == ["3", "1"]
    assert all(20 <= int(s["viewer_count"]) <= 100 for s in filtered)
    assert all(not s.get("is_mature") for s in filtered)
    tagged = filter_streams_for_watch(
        streams, min_viewers=0, exclude_mature=False, tags=["english", "FPS"]
    )
    assert [s["user_id"] for s in tagged] == ["2", "3"]
    assert normalize_watch_tags(" English , fps; English ") == ["English", "fps"]
    picked = pick_random_streams(streams, 2)
    assert len(picked) == 2
    assert len({s["user_id"] for s in picked}) == 2
    lang_streams = [
        {"user_id": "a", "language": "ru"},
        {"user_id": "b", "language": "en"},
        {"user_id": "c", "language": "ru"},
        {"user_id": "d", "language": "de"},
    ]
    preferred = pick_random_streams(lang_streams, 3, prefer_language="ru")
    assert len(preferred) == 3
    assert preferred[0]["language"] == "ru"
    assert preferred[1]["language"] == "ru"
    assert _watch_channel_refs(
        [
            {"user_id": "1", "user_login": "Alice"},
            {"user_id": "1", "user_login": "alice"},
            {"user_id": "2", "user_login": "bob"},
            {"user_id": "", "user_login": "x"},
        ]
    ) == [
        {"user_id": "1", "user_login": "alice"},
        {"user_id": "2", "user_login": "bob"},
    ]
    prefs = WatchPrefs(
        categories=[{"id": "1", "name": "Just Chatting"}],
        min_viewers=10,
        max_viewers=None,
        language="ru",
        tags=["English"],
        exclude_mature=True,
    )
    assert parse_watch_prefs(dump_watch_prefs(prefs)) == prefs
    legacy_list = parse_watch_filters(
        '{"categories":[{"id":"1","name":"Just Chatting"}],"min_viewers":5,'
        '"exclude_mature":true}'
    )
    assert len(legacy_list) == 1
    assert legacy_list[0].prefs.min_viewers == 5
    multi = parse_watch_filters(dump_watch_filters(legacy_list + legacy_list))
    assert len(multi) == 2
    assert parse_watch_prefs("") is None
    assert parse_watch_prefs("{}") is None
    assert WATCH_MAX_FILTERS >= 1

    link = parse_telegram_topic_link("https://t.me/c/themarfa_gaming/30")
    assert link is not None
    assert link.chat_ref == "themarfa_gaming"
    assert link.thread_id == 30
    from links import parse_telegram_public_chat_link

    assert parse_telegram_public_chat_link("https://t.me/aipchat") == "aipchat"
    assert parse_telegram_public_chat_link("https://t.me/aipchat/") == "aipchat"
    assert parse_telegram_public_chat_link("t.me/aipchat") == "aipchat"
    assert parse_telegram_public_chat_link("https://t.me/aipchat/30") is None
    assert parse_telegram_public_chat_link("@aipchat") is None
    assert chat_ref_to_id("1234567890") == -1001234567890
    assert _message_link(-1001234567890, 42) == "https://t.me/c/1234567890/42"
    assert _message_link(-1001234567890, 42, 7) == "https://t.me/c/1234567890/7/42"
    start = _parse_segment_start({"start_time": "2030-01-01T12:00:00Z"})
    assert start is not None
    assert start.year == 2030
    assert _parse_segment_start({"start_time": "bad"}) is None

    pg_url = _normalize_pg_url("postgres://user:pass@host:1234/db")
    assert pg_url.startswith("postgresql://")
    assert "sslmode=require" in pg_url

    plain = Message(message_id=1, date=None, chat=None)
    assert not _is_link_preview_disabled(plain)
    no_preview = Message(
        message_id=2,
        date=None,
        chat=None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    assert _is_link_preview_disabled(no_preview)

    from bot_helpers import message_text_for_template
    from telegram import MessageEntity, User, Chat
    from datetime import datetime as _dt

    def _tmpl_msg(text, entities=None):
        return Message(
            message_id=1,
            date=_dt.utcnow(),
            chat=Chat(1, "private"),
            from_user=User(1, "u", False),
            text=text,
            entities=entities or [],
        )

    assert message_text_for_template(_tmpl_msg("A & B < C")) == "A & B < C"
    assert message_text_for_template(_tmpl_msg("plain {username}")) == (
        "plain {username}"
    )
    custom = _tmpl_msg(
        "😀 live",
        [
            MessageEntity(
                type=MessageEntity.CUSTOM_EMOJI,
                offset=0,
                length=2,
                custom_emoji_id="5535034915403333642",
            )
        ],
    )
    html_tmpl = message_text_for_template(custom)
    assert 'emoji-id="5535034915403333642"' in html_tmpl
    assert "<tg-emoji" in html_tmpl
    assert message_text_for_template(
        _tmpl_msg(
            "#RRSTREAMS hi",
            [MessageEntity(type=MessageEntity.HASHTAG, offset=0, length=10)],
        )
    ) == "#RRSTREAMS hi"

    from i18n import default_utc_offset_minutes_for_locale

    locale_tz = {
        loc: default_utc_offset_minutes_for_locale(loc) for loc in SUPPORTED_LOCALES
    }
    assert locale_tz["ru"] == 180
    assert locale_tz["en"] in (-240, -300)
    assert locale_tz["uk"] in (120, 180)
    assert locale_tz["it"] in (60, 120)
    assert locale_tz["es"] in (60, 120)

    for loc in SUPPORTED_LOCALES:
        help_txt = _help_text(loc)
        assert "/schedule" in help_txt
        assert "/settings" in help_txt
        assert "/stats" not in help_txt
        assert btn("create_schedule", loc) in help_txt
        assert btn("alert_history", loc) in help_txt
        assert btn("other", loc) in help_txt
        assert btn("whisper_alerts", loc) in help_txt
        assert btn("follow_monitor", loc) in help_txt
        assert btn("new", loc)
        assert btn("watch", loc)
        assert btn("settings", loc)
        assert btn("sync_subs", loc)
        assert btn("language", loc)
        welcome = tr("start_welcome", loc)
        assert welcome
        # Same facts/structure as RU for every locale (3 paragraphs, platforms, links).
        welcome_parts = welcome.split("\n\n")
        assert len(welcome_parts) == 3, loc
        for platform in (
            "Twitch",
            "YouTube Live",
            "TikTok",
            "VK Play Live",
            "GoodGame",
            "Trovo",
            "Kick",
            "Telegram",
            "Discord",
        ):
            assert platform in welcome_parts[0], (loc, platform)
        assert "ebhook" in welcome_parts[0].lower(), loc
        mid = welcome_parts[1]
        assert "@themarfa_gaming" in mid and "https://www.twitch.tv/marfapr" in mid, loc
        assert "|" in mid, loc
        new_label = btn("new", loc).lstrip("➕ ").strip()
        assert new_label in welcome_parts[2], (loc, new_label)
        assert tr("start_welcome_demo", loc, channel="marfapr")
        assert tr("start_welcome_demo_offer", loc, channel="marfapr")
        assert tr("welcome_demo_offer_declined", loc)
        assert tr("welcome_demo_offer_unavailable", loc)
        assert btn("welcome_demo_enable", loc)
        assert btn("welcome_demo_edit", loc)
        assert btn("welcome_demo_delete", loc)
        assert btn("welcome_demo_offer_yes", loc)
        assert btn("welcome_demo_offer_no", loc)
        assert btn("welcome_demo_offer_new", loc)
        active_note = tr("import_active_limit_note", loc, limit=5, slots=5)
        assert "5" in active_note
        assert active_note in tr(
            "import_success",
            loc,
            imported=1,
            skipped=0,
            removed_note="",
            limit_note="",
            active_note=active_note,
        )
        assert "5" in tr("enable_first_n", loc, limit=5)
        assert "5" in tr("premium_early_soft", loc, limit=5)
        assert btn("premium_early_continue", loc)
        assert btn("premium_early_back", loc)
        assert tr("alert_pause_button", loc)
        assert tr("alert_pause_done", loc, channel="x")
        assert tr("alert_pause_already", loc, channel="x")
        assert tr("alert_pause_not_found", loc)
        assert "{duration}" in tr("placeholders_page_body", loc)
        assert "{viewer_avg}" in tr("placeholders_page_body", loc)
        assert "{viewer_peak}" in tr("placeholders_page_body", loc)
        assert "{game_description}" in tr("placeholders_page_body", loc)
        assert "{schedule_description}" in tr("placeholders_page_body", loc)
        assert "{game_igdb}" in tr("placeholders_page_body", loc)
        assert "{game_steam}" in tr("placeholders_page_body", loc)
        assert "{url}" in tr("placeholders_page_body", loc)
        assert "{team_name}" in tr("placeholders_page_body", loc)
        assert "{team_member}" in tr("placeholders_page_body", loc)
        assert "{guest_login}" in tr("placeholders_page_body", loc)
        assert "{guest_name}" in tr("placeholders_page_body", loc)
        assert "{guest_url}" in tr("placeholders_page_body", loc)
        assert "{rgg_event}" in tr("placeholders_page_body", loc)
        assert "{rgg_game}" in tr("placeholders_page_body", loc)
        assert "{rgg_turn}" in tr("placeholders_page_body", loc)
        assert "{rgg_url}" in tr("placeholders_page_body", loc)
        assert "rgg.land" in tr("rgg_attribution", loc, url="https://rgg.land")
        assert "Twitch Teams" in tr("alert_type_prompt", loc) or "Twitch Team" in tr(
            "alert_type_prompt", loc
        )
        assert tr("duration_n_unit", loc, n=2, unit=tr("duration_unit_hour_few", loc))
        assert tr("watch_cats_prompt", loc)
        assert tr("watch_cats_lucky", loc)
        lucky_cbs = [
            b.callback_data
            for r in watch_cats_nav_keyboard(loc, has_cats=False).inline_keyboard
            for b in r
        ]
        assert "watch_cat:lucky" not in lucky_cbs
        assert tr("watch_cats_recommended", loc)
        assert tr("watch_recommended_header", loc)
        assert tr("watch_recommended_empty", loc)
        assert tr("watch_lucky_searching", loc)
        assert tr("request_in_progress", loc)
        assert tr("watch_lucky_empty", loc)
        assert tr("watch_tags_prompt", loc)
        assert tr("watch_filt_prompt", loc)
        assert tr("watch_filt_tags", loc)
        assert tr("watch_filt_next", loc)
        assert tr("watch_mode_prompt", loc)
        assert tr("watch_mode_search", loc)
        assert tr("watch_mode_alert", loc)
        assert tr("watch_suggest_header", loc)
        assert tr("watch_suggest_vod_header", loc)
        assert tr(
            "watch_suggest_vod_item",
            loc,
            n=1,
            display="A",
            login="a",
            title="t",
            game="g",
            duration="1h",
            url="https://twitch.tv/videos/1",
        )
        assert tr("watch_create_alerts", loc)
        assert tr("watch_create_alerts_dup", loc)
        assert tr("edit_watch_locked", loc)
        assert tr("edit_game_menu", loc, sub_id=1, username="x", summary="s")
        assert tr("edit_game_cooldown", loc)
        assert tr("edit_game_cooldown_prompt", loc)
        assert tr("edit_game_cooldown_invalid", loc)
        assert tr("sub_list_game_cooldown", loc, minutes=60)
        assert tr("sub_list_game_cooldown_off", loc)
        assert tr("import_mode_prompt", loc)
        assert tr("sync_menu_off", loc)
        assert tr("sync_unfollow_ask", loc, list="@x")
        assert tr("sync_unfollow_yes", loc)
        assert tr("sync_unfollow_no", loc)
        assert tr("image_ask", loc)
        assert tr("image_ask_line_preview", loc, platform="YouTube")
        assert tr("image_ask_line_gif", loc)
        assert tr("image_ask_line_video", loc)
        assert tr("image_ask_line_game", loc, platform="Kick")
        assert tr("image_ask_line_ai", loc)
        assert tr("image_ask_line_own", loc)
        assert tr("image_ask_line_next", loc)
        assert tr("platform_twitch", loc)
        assert tr("image_add", loc)
        assert tr("image_stream_preview", loc)
        assert tr("image_stream_preview_note", loc)
        assert tr("sub_list_image_stream_preview", loc)
        assert tr("image_stream_video_preview", loc)
        assert tr("image_stream_video_preview_note", loc)
        assert tr("sub_list_image_stream_video_preview", loc)
        assert tr("image_stream_file_video_preview", loc)
        assert tr("image_stream_file_video_preview_note", loc)
        assert tr("sub_list_image_stream_file_video_preview", loc)
        assert tr("premium_feat_stream_video_preview", loc)
        assert tr("premium_feat_stream_video_preview_desc", loc)
        assert tr("image_game_cover", loc)
        assert tr("image_game_cover_note", loc)
        assert tr("sub_list_image_game_cover", loc)
        assert tr("image_ai_cover", loc)
        assert tr("image_ai_cover_note", loc)
        assert tr("sub_list_image_ai_cover", loc)
        assert tr("image_ai_unavailable", loc)
        assert tr("premium_feat_ai_image", loc)
        assert tr("premium_feat_ai_image_desc", loc)
        assert tr("edit_image", loc)
        assert tr("edit_image_prompt", loc)
        assert tr("edit_image_delete", loc)
        assert tr("edit_image_keep", loc)
        assert tr("schedule_reminder_prompt", loc)
        assert tr("schedule_reminder_minutes_prompt", loc)
        assert tr(
            "when_stream",
            loc,
            when="01.01.2030 18:00 MSK",
            category="Just Chatting",
        )
        assert tr(
            "when_stream_named",
            loc,
            username="x",
            when="01.01.2030 18:00 MSK",
            category="Just Chatting",
        )
        assert tr("when_stream_no_schedule", loc)
        assert tr("schedule_range_empty_day", loc)
        assert tr("schedule_range_empty_week", loc)
        assert tr("schedule_found_streamers", loc)
        assert tr("schedule_query_working", loc)
        assert tr("cmd_start_desc", loc)
        assert tr("cmd_new_desc", loc)
        assert tr("cmd_import_desc", loc)
        assert tr("cmd_list_desc", loc)
        assert tr("cmd_history_desc", loc)
        assert tr("cmd_other_desc", loc)
        assert tr("cmd_etc_desc", loc)
        assert tr("cmd_chat_desc", loc)
        assert tr("cmd_help_desc", loc)
        assert tr("cmd_settings_desc", loc)
        assert tr("cmd_admin_desc", loc)
        assert tr("cmd_feedback_desc", loc)
        assert tr("cmd_when_desc", loc)
        assert tr("cmd_day_desc", loc)
        assert tr("cmd_week_desc", loc)
        assert tr("max_cmd_start_desc", loc)
        assert tr("max_cmd_link_desc", loc)
        assert tr("max_cmd_list_desc", loc)
        assert tr("max_cmd_unlink_desc", loc)
        assert tr("max_cmd_help_desc", loc)
        fb = tr("feedback", loc, user_id=1)
        assert "t.me/immarfa" in fb
        assert "@immarfa" in fb
        # Help links: same order/URLs in every locale (Chat under Telegram).
        fb_urls = [
            "https://www.twitch.tv/marfapr",
            "https://t.me/themarfa",
            "https://t.me/themarfa_gaming",
            "https://blog.themarfa.name/",
            "https://pingzen.dev/status/twitchbot",
        ]
        fb_pos = [fb.find(u) for u in fb_urls]
        assert all(p >= 0 for p in fb_pos), (loc, fb_pos)
        assert fb_pos == sorted(fb_pos), (loc, fb_pos)
        assert tr("schedule_live_add_prompt", loc)
        assert tr("setup_schedule_only_done", loc, sub_id=1, platform="Kick", twitch_username="x", schedule_reminder_note="r", dest="d", thread_note="")
        assert "Kick" in tr("setup_schedule_only_done", loc, sub_id=1, platform="Kick", twitch_username="x", schedule_reminder_note="r", dest="d", thread_note="")
        assert tr("alert_type_prompt", loc)
        assert tr("alert_type_live", loc)
        assert tr("alert_type_category", loc)
        assert tr("alert_type_upcoming", loc)
        assert tr("alert_type_end", loc)
        assert tr("alert_type_game", loc)
        assert "⭐" not in tr("alert_type_game", loc)
        assert "⭐" in tr("alert_type_category", loc)
        assert "⭐" in tr("alert_type_upcoming", loc)
        assert "⭐" in tr("alert_type_end", loc)
        assert "⭐" in tr("stream_schedule_mode_day_btn", loc)
        assert "⭐" in tr("stream_schedule_mode_vacation_btn", loc)
        assert "⭐" in tr("stream_schedule_mode_skip_today_btn", loc)
        assert tr("edit_type_pick", loc)
        assert tr("list_type_pick", loc)
        assert tr("sub_list_share", loc)
        assert tr("share_friend_prompt", loc, link="https://t.me/bot?start=share_x")
        assert tr("share_offer", loc, username="x", alert_type="live")
        assert tr("share_accept", loc)
        assert tr("share_decline", loc)
        assert tr("share_created", loc, sub_id=1, username="x")
        assert tr("share_created_paused", loc, limit=5)
        assert tr(
            "premium_enable_need_feature",
            loc,
            feature=tr("premium_feat_alert_types", loc),
        )
        assert tr("share_declined", loc)
        assert tr("twitch_link_offer", loc, username="x")
        assert tr("twitch_link_start", loc)
        assert tr("twitch_link_decline", loc)
        assert tr("twitch_link_declined", loc)
        assert tr("twitch_link_using_channel", loc, username="x")
        assert tr("share_invalid", loc)
        assert tr("beta_feat_share_alerts", loc)
        assert tr("beta_feat_share_alerts_desc", loc)
        assert tr("beta_feat_live_remind_button", loc)
        assert tr("beta_feat_live_remind_button_desc", loc)
        assert tr("delete_type_pick", loc)
        assert tr("delete_all", loc)
        assert tr("delete_all_confirm", loc)
        assert tr("delete_all_yes", loc)
        assert tr("delete_all_no", loc)
        assert tr("alert_type_no_schedule", loc)
        assert tr("alert_note_live", loc, twitch_username="x")
        assert tr("alert_note_category", loc, twitch_username="x")
        assert tr("alert_note_end", loc, twitch_username="x")
        assert tr("delete_old_text_category", loc)
        assert tr("sub_list_alert_category", loc)
        assert tr("sub_list_alert_game", loc)
        assert tr("game_type_change_unsupported", loc)
        assert tr("edit_delete_old_menu_category", loc)
        assert tr("edit_change_type", loc)
        assert tr("edit_sec_message", loc)
        assert tr("edit_sec_when", loc)
        assert tr("edit_dest_now", loc, dest="x")
        assert tr("edit_copy", loc)
        assert tr("edit_copy_change", loc)
        assert tr("edit_type_changed", loc, alert_type="x")
        assert tr("edit_copied", loc, sub_id=1, username="x")
        assert tr("edit_copy_cancelled", loc)
        assert tr("btn_demo", loc)
        assert tr("demo_on", loc)
        assert tr("demo_off", loc)
        done = tr(
            "setup_done",
            loc,
            sub_id=1,
            platform="YouTube",
            twitch_username="x",
            image_note="",
            ignore_keywords_note="",
            preview_note="",
            delay_note="",
            repeat_note="",
            schedule_reminder_note="",
            dest="d",
            thread_note="",
            delete_note="",
            delete_fail_note="",
            pin_note="",
            alert_note="ALERT_NOTE_OK",
            telegram_channels_note="",
            alert_settings_note="ALERT_SETTINGS_OK",
        )
        assert "ALERT_NOTE_OK" in done
        assert "<b>" in done
        assert "YouTube" in done
        assert tr("pin_yes", loc)
        assert tr("pin_no", loc)
        assert tr("sub_list_pin_yes", loc)
        assert tr("advanced_options_pin", loc)
        assert tr("premium_feat_pin_message", loc)
        assert tr("edit_schedule_reminder", loc)
        assert tr("edit_schedule_reminder_no_schedule", loc)
        assert tr("channel_dup_prompt", loc)
        found = tr(
            "channel_found",
            loc,
            display_name="x",
            placeholders_link="LINK",
        )
        assert "LINK" in found
        assert "<b>" in found
        assert (
            "при отправке в канал." in found
            or "when sending to a channel." in found
            or "під час надсилання в канал." in found
            or "se l'avviso va in un canale." in found
            or "al enviarlos a un canal." in found
        )
        assert tr("manual_template_confirm", loc)
        assert "Ручной шаблон" in tr("manual_template_confirm", loc) or loc != "ru"
        assert "{username}" in found or "{{username}}" not in found
        assert "Дополнительно" in found or loc != "ru"
        assert "Extras" in found or loc != "en"
        assert "Додатково" in found or loc != "uk"
        assert "Extra" in found or loc != "it"
        assert "Extras" in found or loc != "es"
        assert (
            "без упоминаний" in found.lower()
            or "clean title" in found.lower()
            or "очищення назви" in found.lower()
            or "titolo pulito" in found.lower()
            or "pulizia" in found.lower()
            or "título limpio" in found.lower()
            or "titulo limpio" in found.lower()
            or "título sin texto" in found.lower()
        )
        assert "x в эфире с игрой Just Chatting. Тестовый стрим" in found or loc != "ru"
        assert "x is live with Just Chatting. Test stream" in found or loc in (
            "ru",
            "uk",
            "es",
        )
        assert "x в ефірі з грою Just Chatting. Тестовий стрім" in found or loc != "uk"
        # Italian template example keeps the English sample stream line.
        if loc == "it":
            assert "x is live with Just Chatting. Test stream" in found
        if loc == "es":
            assert "x está en directo con Just Chatting. Transmisión de prueba" in found
        assert tr("advanced_options_strip", loc)
        assert "Без упоминаний" in tr("advanced_options_strip", "ru")
        assert "Clean title" in tr("advanced_options_strip", "en")
        edit_tpl = tr(
            "edit_template_prompt",
            loc,
            sub_id=1,
            placeholders_link="LINK",
            current="{username} live",
            preview="marfapr live",
        )
        assert "LINK" in edit_tpl
        assert "<b>" in edit_tpl
        assert "{username} live" in edit_tpl
        assert "marfapr live" in edit_tpl
        assert (
            "Current format" in edit_tpl
            or "Текущий формат" in edit_tpl
            or "Поточний формат" in edit_tpl
            or "Formato attuale" in edit_tpl
            or "Formato actual" in edit_tpl
        )
        assert (
            "How it will look" in edit_tpl
            or "Как будет выглядеть" in edit_tpl
            or "Як виглядатиме" in edit_tpl
            or "Come apparirà" in edit_tpl
            or "Aspecto final" in edit_tpl
        )
        assert "Очистка названия" not in edit_tpl and "Clean title" not in edit_tpl
        edit_manual = tr(
            "edit_template_prompt_manual",
            loc,
            sub_id=1,
            placeholders_link="LINK",
        )
        assert "LINK" in edit_manual
        assert "{username}" in edit_manual or "{{username}}" in edit_manual
        assert (
            "Current format" not in edit_manual
            and "Текущий формат" not in edit_manual
            and "Поточний формат" not in edit_manual
            and "Formato attuale" not in edit_manual
            and "Formato actual" not in edit_manual
        )
        assert (
            "How it will look" not in edit_manual
            and "Как будет выглядеть" not in edit_manual
            and "Як виглядатиме" not in edit_manual
            and "Come apparirà" not in edit_manual
            and "Aspecto final" not in edit_manual
        )
        assert (
            "Send a new message template" in edit_manual
            or "Отправьте новый шаблон сообщения" in edit_manual
            or "Надішліть новий шаблон повідомлення" in edit_manual
            or "Invia un nuovo template di messaggio" in edit_manual
            or "Envía una nueva plantilla de mensaje" in edit_manual
        )
        feedback = tr("feedback", loc, user_id=42)
        assert "42" in feedback
        assert "<code>42</code>" in feedback
        assert "@immarfa" in feedback
        assert "t.me/themarfa_gaming" in feedback
        assert "pingzen.dev/status/twitchbot" in feedback
        assert 'href="https://www.igdb.com"' in feedback
        from i18n import gaugedb_attribution, igdb_attribution, rgg_attribution

        attr = igdb_attribution(loc)
        assert 'href="https://www.igdb.com"' in attr
        gdb_attr = gaugedb_attribution(loc)
        assert 'href="https://gaugedb.com"' in gdb_attr
        rgg_attr = rgg_attribution(loc)
        assert 'href="https://rgg.land"' in rgg_attr
        assert "{steam_price}" in tr("placeholders_page_body", loc)
        assert "{gaugedb}" in tr("placeholders_page_body", loc)
        if loc == "en":
            assert "powered by" in feedback.lower()
            assert "powered by" in attr.lower()
        elif loc == "ru":
            assert "метаданные игр" in feedback.lower()
            assert "метаданные игр" in attr.lower()
        assert "powered by" in tr("igdb_attribution", "en", url="https://www.igdb.com").lower()
        assert "bot_version" not in feedback
        assert "Версия бота" not in feedback
        assert "Bot version" not in feedback
        assert "GitHub Issues" not in feedback
        assert 'href="https://www.igdb.com"' in tr("ignore_igdb_prompt", loc)
        from unittest.mock import patch

        from i18n import guide_keyboard, guide_url

        assert btn("guide", loc)
        with patch("config.PUBLIC_BASE_URL", "https://example.com"):
            assert "guide?lang=" in guide_url(loc)
            gkb = guide_keyboard(loc)
            assert gkb is not None
            assert gkb.inline_keyboard[0][0].url.endswith(f"guide?lang={loc}")
        with patch("config.PUBLIC_BASE_URL", ""):
            assert guide_url(loc) == ""
            assert guide_keyboard(loc) is None

    import asyncio

    async def _edit_template_prompt_hides_manual_format() -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from bot import _prompt_edit_template

        stored = "{username} в эфире с игрой {game}. {name}\n{url}"
        bot = MagicMock()
        bot.send_message = AsyncMock()
        manual_sub = SimpleNamespace(
            message_template=stored,
            twitch_username="marfapr",
            manual_template=True,
        )
        await _prompt_edit_template(
            bot=bot, user_id=1, lang="ru", sub=manual_sub, sub_num=4
        )
        manual_text = bot.send_message.await_args.kwargs["text"]
        assert "Текущий формат" not in manual_text
        assert "Как будет выглядеть" not in manual_text
        assert stored not in manual_text
        assert "Отправьте новый шаблон сообщения" in manual_text

        bot.send_message.reset_mock()
        plain_sub = SimpleNamespace(
            message_template=stored,
            twitch_username="marfapr",
            manual_template=False,
        )
        await _prompt_edit_template(
            bot=bot, user_id=1, lang="ru", sub=plain_sub, sub_num=4
        )
        plain_text = bot.send_message.await_args.kwargs["text"]
        assert "Текущий формат" in plain_text
        assert "Как будет выглядеть" in plain_text
        assert stored in plain_text

    asyncio.run(_edit_template_prompt_hides_manual_format())

    from health import _guide_page

    # Guide HTML lives in Marfa/Twichxtelegramghost; the bot no longer serves it.
    assert _guide_page("ru") is None
    assert _guide_page("en") is None

    from i18n import (
        premium_early_keyboard,
        welcome_demo_keyboard,
        welcome_demo_offer_keyboard,
        welcome_start_keyboard,
    )
    from handlers.subscriptions import _import_result_keyboard
    from premium_handlers import user_needs_early_premium_soft

    start_kb = welcome_start_keyboard("ru")
    assert [b.callback_data for b in start_kb.inline_keyboard[0]] == [
        "welcome_start:new",
        "welcome_start:help",
    ]
    kb = welcome_demo_keyboard("ru", 42)
    assert kb.inline_keyboard[0][0].callback_data == "welcome_en:42"
    assert kb.inline_keyboard[0][1].callback_data == "welcome_del:42"
    kb_on = welcome_demo_keyboard("ru", 42, enabled=True)
    assert kb_on.inline_keyboard[0][0].callback_data == "edit:42"
    assert kb_on.inline_keyboard[0][1].callback_data == "welcome_del:42"
    offer_kb = welcome_demo_offer_keyboard("ru")
    assert offer_kb.inline_keyboard[0][0].callback_data == "welcome_offer:yes"
    assert {b.callback_data for b in offer_kb.inline_keyboard[1]} == {
        "welcome_offer:new",
        "welcome_offer:no",
    }

    pek = premium_early_keyboard("ru")
    assert pek.inline_keyboard[0][0].callback_data == "premium_early:continue"
    assert pek.inline_keyboard[1][0].callback_data == "premium_early:back"

    class _EarlyDb:
        def list_alert_history(self, uid, *, limit=1):
            return []

        def get_user_first_seen(self, uid):
            from datetime import datetime, timezone

            return datetime.now(timezone.utc)

    assert user_needs_early_premium_soft(_EarlyDb(), 1) is True

    class _ImpSub:
        def __init__(self, i: int):
            self.id = i
            self.twitch_user_id = str(i)
            self.twitch_username = f"ch{i}"
            self.enabled = False

    imp_kb = _import_result_keyboard(
        "ru", [_ImpSub(1), _ImpSub(2), _ImpSub(3)], free_active_limit=2
    )
    assert "2" in (imp_kb.inline_keyboard[0][0].text or "")
    assert imp_kb.inline_keyboard[0][0].callback_data == "enable_all"
    assert "1/2" in (imp_kb.inline_keyboard[1][0].text or "")

    from db.models import migrate_sub_fields_for_alert_type

    base = {
        "dest_type": "channel",
        "delete_previous": True,
        "notify_delete_fail": True,
        "delete_other_alerts": True,
        "suppress_repeat_minutes": 15,
        "schedule_reminder_minutes": 30,
        "schedule_reminder_configured": True,
        "delay_minutes": 5,
        "notify_on_live": True,
        "notify_on_end": False,
        "notify_on_category_change": False,
    }
    cat = migrate_sub_fields_for_alert_type(base, "category")
    assert cat["notify_on_category_change"] is True
    assert cat["suppress_repeat_minutes"] == 0
    assert cat["schedule_reminder_minutes"] == 0
    assert cat["delete_other_alerts"] is False
    upcoming = migrate_sub_fields_for_alert_type(base, "upcoming")
    assert upcoming["delay_minutes"] == 0
    assert upcoming["suppress_repeat_minutes"] == 0
    with_remind = dict(base)
    with_remind["attach_live_remind_button"] = True
    with_remind["notify_on_schedule_cancel"] = True
    with_remind["schedule_cancel_template"] = "cancelled {date}"
    with_remind["schedule_reminder_block_repeats"] = True
    live_clears = migrate_sub_fields_for_alert_type(with_remind, "live")
    assert live_clears["attach_live_remind_button"] is False
    assert live_clears["notify_on_schedule_cancel"] is False
    assert live_clears["schedule_cancel_template"] == ""
    assert live_clears["schedule_reminder_block_repeats"] is False
    with_collab = dict(with_remind)
    with_collab["notify_on_collab"] = True
    with_collab["collab_message_template"] = "with {guest_login}"
    with_collab["collab_edit_previous"] = True
    end_clears = migrate_sub_fields_for_alert_type(with_collab, "end")
    assert end_clears["notify_on_collab"] is False
    assert end_clears["collab_message_template"] == ""
    assert end_clears["collab_edit_previous"] is False
    live_from_end = dict(with_collab)
    live_from_end["notify_on_end"] = True
    live_from_end["end_edit_live_alert"] = True
    live_clears_end_edit = migrate_sub_fields_for_alert_type(live_from_end, "live")
    assert live_clears_end_edit["end_edit_live_alert"] is False


    # message_fx: typing + draft stream with classic fallback
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from message_fx import (
        growing_prefixes,
        install_message_fx,
        message_fx_disabled,
        stream_draft_then,
        _plain_for_draft,
    )

    assert growing_prefixes("short") == []
    prefs = growing_prefixes("alpha bravo charlie delta echo foxtrot golf hotel")
    assert prefs and all(prefs[i] in prefs[i + 1] for i in range(len(prefs) - 1))
    assert _plain_for_draft("<b>Hi</b> &amp; you", parse_mode="HTML") == "Hi & you"

    class _FrozenBot:
        """Mimic PTB ExtBot: instance attrs cannot be assigned normally."""

        def __setattr__(self, key, value):
            raise AttributeError(
                f"Attribute `{key}` of class `{type(self).__name__}` can't be set!"
            )

    frozen = _FrozenBot()
    object.__setattr__(frozen, "send_message", AsyncMock(return_value="ok"))
    object.__setattr__(frozen, "send_chat_action", AsyncMock(return_value=True))
    object.__setattr__(
        frozen, "send_message_draft", AsyncMock(side_effect=RuntimeError("no draft"))
    )
    # ExtBot is not weak-referenceable; prefs must use id(bot), not WeakKeyDictionary.
    class _NoWeak:
        __slots__ = ()

    no_weak = _NoWeak()
    from message_fx import _draft_on_for, _remember_draft_pref

    _remember_draft_pref(no_weak, lambda _uid: False)
    assert _draft_on_for(no_weak, 42) is False
    _remember_draft_pref(no_weak, lambda _uid: True)
    assert _draft_on_for(no_weak, 42) is True

    bot = MagicMock()
    original_send = AsyncMock(return_value="ok")
    bot.send_message = original_send
    bot.send_chat_action = AsyncMock(return_value=True)
    bot.send_message_draft = AsyncMock(side_effect=RuntimeError("no draft"))
    bot._message_fx_installed = False
    install_message_fx(bot)

    async def _fx_roundtrip() -> None:
        # Draft fails → still classic send after typing.
        assert await bot.send_message(42, "x" * 80) == "ok"
        bot.send_chat_action.assert_awaited()
        bot.send_message_draft.assert_awaited()
        assert original_send.await_count == 1

        bot.send_chat_action.reset_mock()
        bot.send_message_draft.reset_mock()
        original_send.reset_mock()
        with message_fx_disabled():
            await bot.send_message(42, "x" * 80)
        bot.send_chat_action.assert_not_awaited()
        bot.send_message_draft.assert_not_awaited()
        assert original_send.await_count == 1

        # Preference off: classic only (no typing/draft).
        bot.send_chat_action.reset_mock()
        bot.send_message_draft.reset_mock()
        original_send.reset_mock()
        bot2 = MagicMock()
        orig2 = AsyncMock(return_value="ok")
        bot2.send_message = orig2
        bot2.send_chat_action = AsyncMock()
        bot2.send_message_draft = AsyncMock()
        bot2._message_fx_installed = False
        install_message_fx(bot2, draft_enabled=lambda _uid: False)
        await bot2.send_message(42, "x" * 80)
        bot2.send_chat_action.assert_not_awaited()
        bot2.send_message_draft.assert_not_awaited()
        assert orig2.await_count == 1

        # Group chats: classic only.
        bot.send_chat_action.reset_mock()
        await bot.send_message(-1001, "x" * 80)
        bot.send_chat_action.assert_not_awaited()

        # Reply keyboard: no draft (clients can drop the keyboard after sendMessageDraft).
        from telegram import KeyboardButton, ReplyKeyboardMarkup

        bot.send_chat_action.reset_mock()
        bot.send_message_draft.reset_mock()
        original_send.reset_mock()
        kb = ReplyKeyboardMarkup([[KeyboardButton("A")]], resize_keyboard=True)
        await bot.send_message(42, "x" * 80, reply_markup=kb)
        bot.send_chat_action.assert_not_awaited()
        bot.send_message_draft.assert_not_awaited()
        assert original_send.await_count == 1

        ok = await stream_draft_then(bot, 42, "plain " * 20)
        assert ok is False  # mock still raises

        bot2 = MagicMock()
        bot2.send_message_draft = AsyncMock(return_value=True)
        assert await stream_draft_then(bot2, 42, "plain " * 20) is True
        assert bot2.send_message_draft.await_count >= 1

        from outbound_messages import last_outbound

        tracked_uid = 987654321
        assert last_outbound(tracked_uid) is None
        await bot.send_message(tracked_uid, "tracked")
        tracked = last_outbound(tracked_uid)
        assert tracked is not None and tracked[0] == "reply"

        # _send_dm_html records outbound_kind for bot_blocked last_bot_message_kind
        from bot_helpers import _send_dm_html

        kind_uid = 987654322
        dm_bot = MagicMock()
        dm_bot.send_message = AsyncMock(return_value=MagicMock(message_id=99))
        dm_db = MagicMock()
        dm_db.get_notifications_paused_until = MagicMock(return_value=0)
        status = await _send_dm_html(
            dm_bot,
            dm_db,
            kind_uid,
            "<b>hi</b>",
            outbound_kind="twitch_status",
        )
        assert status == "sent"
        kind_tracked = last_outbound(kind_uid)
        assert kind_tracked is not None and kind_tracked[0] == "twitch_status"

    asyncio.run(_fx_roundtrip())

    # request_progress: rich thinking draft with timer; classic fallback
    from request_progress import (
        format_elapsed,
        progress_plain_text,
        progress_thinking_html,
        request_progress,
        reset_progress_emoji_for_tests,
    )
    from rich_message import reset_rich_support_for_tests

    assert format_elapsed(65) == "1:05"
    assert format_elapsed(3661) == "1:01:01"
    plain = progress_plain_text("ru", 12)
    assert "Выполняю запрос" in plain
    assert "0:12" in plain
    assert plain.startswith("⏳")
    think = progress_thinking_html("en", 5, custom_emoji_id="123")
    assert "<thinking>" in think
    assert "tg-emoji" in think
    assert 'emoji-id="123"' in think
    assert "Executing request" in think
    assert "0:05" in think
    assert progress_thinking_html("en", 0, custom_emoji_id=None).startswith(
        "<thinking>⏳"
    )

    async def _progress_roundtrip() -> None:
        reset_rich_support_for_tests()
        reset_progress_emoji_for_tests()
        bot = AsyncMock()
        bot.get_sticker_set = AsyncMock(
            side_effect=RuntimeError("no stickers in test")
        )
        bot.do_api_request = AsyncMock(return_value=True)
        async with request_progress(bot, 99, "en"):
            await asyncio.sleep(0.01)
        assert bot.do_api_request.await_count >= 1
        first = bot.do_api_request.await_args_list[0]
        assert first.args[0] == "sendRichMessageDraft"
        kwargs = first.kwargs.get("api_kwargs") or {}
        assert kwargs.get("can_stop") is False
        assert "draft_id" in kwargs
        html_body = (kwargs.get("rich_message") or {}).get("html") or ""
        assert "<thinking>" in html_body
        assert "Executing request" in html_body

        reset_rich_support_for_tests()
        reset_progress_emoji_for_tests()
        fail_bot = AsyncMock()
        fail_bot.get_sticker_set = AsyncMock(side_effect=RuntimeError("x"))
        from telegram.error import BadRequest

        fail_bot.do_api_request = AsyncMock(
            side_effect=BadRequest("Unknown method")
        )
        status = MagicMock()
        status.message_id = 7
        status.edit_text = AsyncMock()
        fail_bot.send_message = AsyncMock(return_value=status)
        fail_bot.delete_message = AsyncMock()
        async with request_progress(fail_bot, 99, "ru"):
            await asyncio.sleep(0.01)
        fail_bot.send_message.assert_awaited()
        sent = fail_bot.send_message.await_args.kwargs.get("text") or ""
        assert "Выполняю запрос" in str(sent)
        fail_bot.delete_message.assert_awaited()

        # delay_s: fast exit must not paint (no sticker / draft overhead).
        reset_rich_support_for_tests()
        reset_progress_emoji_for_tests()
        quiet = AsyncMock()
        quiet.get_sticker_set = AsyncMock(
            side_effect=RuntimeError("should not run")
        )
        quiet.do_api_request = AsyncMock(return_value=True)
        quiet.send_message = AsyncMock()
        async with request_progress(quiet, 99, "en", delay_s=0.5):
            await asyncio.sleep(0.01)
        quiet.get_sticker_set.assert_not_awaited()
        quiet.do_api_request.assert_not_awaited()
        quiet.send_message.assert_not_awaited()

    asyncio.run(_progress_roundtrip())

    # Schedule cancel: today-only emptied day + suppress during our publish.
    from schedule_cancel import (
        build_schedule_day_map,
        find_emptied_schedule_days,
        schedule_cancel_suppressed,
        schedule_reminder_blocked_for_day,
        schedule_reminder_poll_stop_before,
        segment_description,
        segment_game_or_title,
        suppress_schedule_cancel,
    )

    poll_cut = schedule_reminder_poll_stop_before(
        datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc),
        extra_minutes=60,
    )
    assert poll_cut == "2026-12-01T19:00:00Z"

    assert schedule_reminder_blocked_for_day(
        block_repeats=True, last_day="2026-09-22", segment_day="2026-09-22"
    )
    assert not schedule_reminder_blocked_for_day(
        block_repeats=True, last_day="2026-09-22", segment_day="2026-09-23"
    )
    assert not schedule_reminder_blocked_for_day(
        block_repeats=False, last_day="2026-09-22", segment_day="2026-09-22"
    )

    assert (
        segment_game_or_title(
            {"title": "Вахта Хоррор", "category": None}
        )
        == "Вахта Хоррор"
    )
    assert (
        segment_description(
            {"title": "Вахта Хоррор", "category": None}
        )
        == ""
    )
    assert (
        segment_game_or_title(
            {"title": "Custom", "category": {"name": "Just Chatting"}}
        )
        == "Just Chatting"
    )
    assert (
        segment_description(
            {"title": "Custom", "category": {"name": "Just Chatting"}}
        )
        == "Custom"
    )
    assert (
        segment_description(
            {
                "title": "Just Chatting",
                "category": {"name": "Just Chatting"},
            }
        )
        == ""
    )
    assert (
        segment_game_or_title({"title": "Snap", "game": ""}) == "Snap"
    )
    assert (
        render_template(
            "{game} | {schedule_description}",
            CHANNEL,
            "Just Chatting",
            "Custom",
            extra={"schedule_description": "Custom"},
        )
        == "Just Chatting | Custom"
    )
    assert (
        render_template("{schedule_description}", CHANNEL, "G", "N")
        == "—"
    )

    now_sc = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
    prev_sc = {
        "2026-09-22": [
            {
                "id": "t",
                "start": "2026-09-22T18:00:00+00:00",
                "title": "Today",
                "game": "JC",
            }
        ],
        "2026-09-23": [
            {
                "id": "a",
                "start": "2026-09-23T12:30:00+00:00",
                "title": "Thu",
                "game": "JC",
            }
        ],
        "2026-09-25": [
            {
                "id": "b",
                "start": "2026-09-25T12:30:00+00:00",
                "title": "Fri",
                "game": "JC",
            }
        ],
    }
    # Adding a future-day slot must not look like a cancel.
    cur_add = {
        "2026-09-22": list(prev_sc["2026-09-22"]),
        "2026-09-23": [
            {
                "id": "a",
                "start": "2026-09-23T12:30:00+00:00",
                "title": "Thu",
                "game": "JC",
            },
            {
                "id": "c",
                "start": "2026-09-23T15:00:00+00:00",
                "title": "Thu2",
                "game": "JC",
            },
        ],
        "2026-09-25": list(prev_sc["2026-09-25"]),
    }
    assert (
        find_emptied_schedule_days(prev_sc, cur_add, now=now_sc, tz_name="UTC") == []
    )
    # Future Friday wiped → ignore (cancel is today-only).
    cur_cancel_fri = {
        "2026-09-22": list(prev_sc["2026-09-22"]),
        "2026-09-23": list(prev_sc["2026-09-23"]),
    }
    assert (
        find_emptied_schedule_days(
            prev_sc, cur_cancel_fri, now=now_sc, tz_name="UTC"
        )
        == []
    )
    # Today wiped, future days kept → cancel today.
    cur_cancel_today = {
        "2026-09-23": list(prev_sc["2026-09-23"]),
        "2026-09-25": list(prev_sc["2026-09-25"]),
    }
    emptied_today = find_emptied_schedule_days(
        prev_sc, cur_cancel_today, now=now_sc, tz_name="UTC"
    )
    assert [d for d, _ in emptied_today] == ["2026-09-22"]
    # Past-only today slot never cancels.
    assert find_emptied_schedule_days(
        {
            "2026-09-22": [
                {
                    "id": "x",
                    "start": "2026-09-22T08:00:00+00:00",
                    "title": "",
                    "game": "",
                }
            ]
        },
        {},
        now=now_sc,
        tz_name="UTC",
    ) == []
    segs_today_only_past = [
        {
            "id": "past",
            "start_time": "2026-09-22T08:00:00Z",
            "title": "gone",
            "category": {"name": "JC"},
        }
    ]
    today_map = build_schedule_day_map(
        segs_today_only_past, now=now_sc, tz_name="UTC"
    )
    assert "2026-09-22" not in today_map
    bot_data_sc: dict = {}
    assert schedule_cancel_suppressed(bot_data_sc, "42") is False
    suppress_schedule_cancel(bot_data_sc, "42", seconds=120)
    assert schedule_cancel_suppressed(bot_data_sc, "42") is True
    assert schedule_cancel_suppressed(bot_data_sc, "42", now_ts=1e12) is False

    _check_screen_registry()
    _check_streamer_telegram_links()
    _check_admin_sub_table()


def _check_admin_sub_table() -> None:
    """Admin lookup <pre> table stays two columns on phone width."""
    from handlers.admin_subscription_lookup import (
        _FIELD_LIMITS,
        _PAGE_SIZE,
        _PRE_LINE_WIDTH,
        _TABLE_FIELDS,
        _html_link,
        _more_markup,
        _render_table,
        _stream_channel_link,
        _stream_platform_key,
    )
    from i18n import btn

    assert _PAGE_SIZE == 5
    more_kb = _more_markup(42, 5, "ru")
    more_row = more_kb.inline_keyboard[0][0]
    assert more_row.text == btn("admin_sub_more", "ru")
    assert more_row.callback_data == "admin_sub:more:42:5"
    assert btn("admin_sub_more", "ru") == "Загрузить ещё"
    from db.models import Subscription

    rows = [
        (name, "x" * 80 if name == "message_template" else "true")
        for name in _TABLE_FIELDS
    ]
    text = _render_table(rows, limits=_FIELD_LIMITS)
    assert "last_sche…segment_id" in text, (
        "long field names must be clipped head+tail in the name column"
    )
    assert "last_sche…minder_day" in text
    assert "stream_link" in _TABLE_FIELDS
    assert "twitch_link" not in _TABLE_FIELDS
    for line in text.splitlines():
        assert len(line) <= _PRE_LINE_WIDTH, (
            f"pre line too wide for phone Telegram ({len(line)}): {line!r}"
        )
    id_line = next(ln for ln in text.splitlines() if ln.startswith("id "))
    assert id_line == f"{'id':<20}  true"

    def _sub(**overrides: object) -> Subscription:
        base: dict = {
            "id": 1,
            "owner_id": 1,
            "twitch_username": "x",
            "twitch_user_id": "1",
            "message_template": "x",
            "dest_type": "dm",
            "chat_id": 1,
            "thread_id": None,
            "enabled": True,
            "delete_previous": False,
            "notify_delete_fail": False,
            "disable_link_preview": True,
            "strip_name_mentions": False,
            "attach_chat_button": False,
            "attach_live_remind_button": False,
            "custom_buttons": "[]",
            "multistream_channels": "[]",
            "delay_minutes": 0,
            "suppress_repeat_minutes": 0,
            "schedule_reminder_minutes": 0,
            "schedule_reminder_configured": False,
            "notify_on_live": True,
            "notify_on_end": False,
            "notify_on_category_change": False,
        }
        base.update(overrides)
        return Subscription(**base)  # type: ignore[arg-type]

    # External platforms must not get a twitch.tv link in admin lookup.
    tiktok = _sub(
        twitch_username="@lymantiktok",
        twitch_user_id="ext:tiktok:lymantiktok",
        stream_platform="tiktok",
        stream_url="https://www.tiktok.com/@lymantiktok/live",
    )
    assert _stream_platform_key(tiktok) == "tiktok"
    url, label = _stream_channel_link(tiktok)
    assert url == "https://www.tiktok.com/@lymantiktok/live"
    assert label == "TikTok"
    assert "twitch.tv" not in url

    kick = _sub(
        id=2,
        twitch_username="xqc",
        twitch_user_id="ext:kick:xqc",
        stream_platform="kick",
        stream_url="",
    )
    kick_url, kick_label = _stream_channel_link(kick)
    assert kick_url == "https://kick.com/xqc"
    assert kick_label == "Kick"

    twitch = _sub(
        id=3,
        twitch_username="marfapr",
        twitch_user_id="123",
        stream_platform="twitch",
    )
    tw_url, tw_label = _stream_channel_link(twitch)
    assert tw_url == "https://www.twitch.tv/marfapr"
    assert tw_label == "Twitch"

    # quote=False on href broke Telegram HTML when URL contained " (empty attr name).
    quoted = _html_link('https://ex.ample/q="x"', "Twitch")
    assert quoted is not None
    assert 'href="https://ex.ample/q=&quot;x&quot;"' in quoted
    assert _html_link("", "x") is None
    assert _html_link("—", "x") is None


def _check_streamer_telegram_links() -> None:
    """Helix→curated sync and setup_done channel block (no network)."""
    import tempfile
    from pathlib import Path

    from db.sqlite import SqliteDatabase
    from i18n import t
    from streamer_telegram import (
        SOURCE_CURATED,
        SOURCE_HELIX,
        SOURCE_SUBSCRIPTION,
        collect_helix_description_links,
        extract_telegram_urls_from_text,
        format_links_block,
        format_telegram_channels_setup_note,
        list_possible_telegram_urls,
        normalize_telegram_public_url,
        record_subscription_dest_link,
        seed_curated_links,
        should_include_streamer_telegram_in_setup,
        sync_curated_from_helix,
    )

    assert normalize_telegram_public_url("https://t.me/RetrogamesPub") == (
        "https://t.me/retrogamespub"
    )
    assert normalize_telegram_public_url("t.me/joinchat/AAAA") is None
    assert extract_telegram_urls_from_text(
        "tg https://t.me/Foo_Bar and telegram.me/s/Foo_Bar also t.me/BazChan123"
    ) == ["https://t.me/foo_bar", "https://t.me/bazchan123"]

    class _Twitch:
        def __init__(self) -> None:
            self.description = "links: https://t.me/FromBioOnly other text"

        def get_user(self, login: str):
            assert login == "chelovekgleb"
            return {
                "login": "chelovekgleb",
                "description": self.description,
            }

    with tempfile.TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "streamer_tg.db")
        tw = _Twitch()
        collect_helix_description_links(db, tw, "ChelovekGleb")
        assert db.list_streamer_telegram_urls(
            "chelovekgleb", source=SOURCE_CURATED
        ) == ["https://t.me/frombioonly"]
        assert db.list_streamer_telegram_urls(
            "chelovekgleb", source=SOURCE_HELIX
        ) == []

        assert (
            record_subscription_dest_link(
                db,
                twitch_login="chelovekgleb",
                dest_type="channel",
                chat_username="CrowdDest",
                chat_id=-1001,
            )
            == "https://t.me/crowddest"
        )
        assert (
            record_subscription_dest_link(
                db,
                twitch_login="chelovekgleb",
                dest_type="dm",
                chat_username="ShouldSkip",
            )
            is None
        )
        urls = list_possible_telegram_urls(db, "chelovekgleb")
        assert urls == ["https://t.me/frombioonly"]
        curated_note = format_telegram_channels_setup_note(
            db, "ru", "chelovekgleb"
        )
        assert "<b>Telegram-каналы для chelovekgleb:</b>" in curated_note
        assert "https://t.me/frombioonly" in curated_note
        assert "не является официальной" not in curated_note
        done = t(
            "setup_done",
            "ru",
            sub_id=1,
            platform="Twitch",
            twitch_username="chelovekgleb",
            image_note="",
            ignore_keywords_note="",
            preview_note="",
            delay_note="",
            repeat_note="",
            schedule_reminder_note="",
            dest="ЛС",
            thread_note="",
            delete_note="",
            delete_fail_note="",
            pin_note="",
            alert_note=t(
                "alert_note_live", "ru", twitch_username="chelovekgleb"
            ),
            telegram_channels_note=curated_note,
            alert_settings_note="ALERT_SETTINGS_OK",
        )
        assert "<b>✅ Настройка завершена!</b>" in done
        assert "Когда chelovekgleb начнёт стрим" in done
        assert done.index("начнёт стрим") < done.index("Telegram-каналы")

        tw.description = "now https://t.me/NewBioChan"
        sync_curated_from_helix(db, tw, "@ChelovekGleb")
        assert list_possible_telegram_urls(db, "chelovekgleb") == [
            "https://t.me/newbiochan"
        ]
        assert db.list_streamer_telegram_urls(
            "chelovekgleb", source=SOURCE_SUBSCRIPTION
        ) == ["https://t.me/crowddest"]

        db2 = SqliteDatabase(Path(tmp) / "streamer_tg_crowd.db")
        assert (
            record_subscription_dest_link(
                db2,
                twitch_login="crowdonly",
                dest_type="channel",
                chat_username="OnlyCrowd",
                chat_id=-1002,
            )
            == "https://t.me/onlycrowd"
        )
        crowd_note = format_telegram_channels_setup_note(db2, "ru", "crowdonly")
        assert "<b>Возможные Telegram-каналы" in crowd_note
        assert "не является официальной" in crowd_note

        assert SOURCE_HELIX and SOURCE_CURATED and SOURCE_SUBSCRIPTION
        assert seed_curated_links(db) >= 1
        marfa = list_possible_telegram_urls(db, "marfapr")
        assert "https://t.me/themarfa" in marfa
        assert "https://t.me/themarfa_gaming" in marfa
        assert "https://t.me/aipchat" in marfa
        assert seed_curated_links(db) == 0

        class _MarfaTwitch:
            def get_user(self, login: str):
                assert login == "marfapr"
                return {
                    "login": "marfapr",
                    "description": "https://t.me/fromhelixmarfa",
                }

        sync_curated_from_helix(db, _MarfaTwitch(), "marfapr")
        marfa_after = list_possible_telegram_urls(db, "marfapr")
        assert "https://t.me/fromhelixmarfa" in marfa_after
        assert "https://t.me/themarfa" in marfa_after

        assert should_include_streamer_telegram_in_setup("live")
        assert should_include_streamer_telegram_in_setup("upcoming")
        assert should_include_streamer_telegram_in_setup("")
        assert not should_include_streamer_telegram_in_setup("game")
        assert not should_include_streamer_telegram_in_setup("drops")
        assert format_links_block(["https://t.me/a"]) == "• https://t.me/a"


def _check_screen_registry() -> None:
    """i18n screen registry: one declaration per screen, main_menu the only sticky."""
    import ast
    from pathlib import Path

    import i18n
    from bot_helpers import _coerce_main_reply_keyboard
    from i18n import (
        SCREEN_BUILDER_ALIASES,
        SCREEN_REGISTRY,
        SUPPORTED_LOCALES,
        build_screen,
        screen_key_for_markup,
        sticky_screen_keys,
    )
    from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup

    assert sticky_screen_keys() == frozenset({"main_menu"}), (
        f"only main_menu is sticky, declared: {sorted(sticky_screen_keys())}"
    )

    # Demo mode posts main_menu(demo_active=True); it is the sticky main menu,
    # not a submenu to coerce.
    for loc in SUPPORTED_LOCALES:
        demo = i18n.main_menu(loc, demo_active=True)
        assert screen_key_for_markup(demo, sticky_only=True) == "main_menu", (
            f"demo main_menu for {loc} must be the sticky main menu"
        )
        coerced_demo = _coerce_main_reply_keyboard(
            demo, chat_id=7, user_id=7, lang=loc
        )
        assert coerced_demo.keyboard == demo.keyboard, (
            f"demo main_menu for {loc} must not be coerced"
        )
    for spec in SCREEN_REGISTRY.values():
        if spec.sticky:
            assert spec.kind == "reply", (
                f"{spec.key}: a sticky screen posts a reply keyboard"
            )
        for loc in SUPPORTED_LOCALES:
            for args in spec.arg_sets():
                markup = spec.builder(loc, **args)
                where = f"{spec.key} {args} for {loc}"
                if isinstance(markup, ReplyKeyboardMarkup):
                    kind = "reply"
                elif isinstance(markup, InlineKeyboardMarkup):
                    kind = "inline"
                else:
                    kind = "unknown"
                assert kind == spec.kind, f"{where} builds {kind}"
                mapped = screen_key_for_markup(markup)
                assert mapped == spec.key, f"{where} maps to {mapped}"

    # An undeclared navigation screen must fail here, not later in navigation.
    source = (Path(__file__).resolve().parents[1] / "i18n.py").read_text(
        encoding="utf-8"
    )
    declared = {spec.builder.__name__ for spec in SCREEN_REGISTRY.values()}
    declared |= set(SCREEN_BUILDER_ALIASES)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and i18n.NAV_SCREEN_BUILDER_RE.match(
            node.name
        ):
            assert node.name in declared, (
                f"i18n.{node.name} is a navigation screen without a "
                "SCREEN_REGISTRY entry"
            )

    # Menu send sites: the sticky screen passes, every other reply screen is coerced.
    for spec in SCREEN_REGISTRY.values():
        if spec.kind != "reply":
            continue
        for args in spec.arg_sets():
            markup = spec.builder("ru", **args)
            coerced = _coerce_main_reply_keyboard(
                markup, chat_id=7, user_id=7, lang="ru"
            )
            if spec.sticky:
                assert coerced.keyboard == markup.keyboard, (
                    f"{spec.key} {args} must stay sticky"
                )
            else:
                assert screen_key_for_markup(coerced, sticky_only=True) == "main_menu", (
                    f"{spec.key} {args} must be coerced to main_menu"
                )
