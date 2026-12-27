"""Multistream gate: send Twitch live alert only if all linked platforms are online."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import requests

from config import (
    CHECK_INTERVAL,
    DATABASE_PATH,
    TIKTOK_PROXY_URL,
    YOUTUBE_API_KEY,
    YOUTUBE_DATA_UNITS_PER_DAY,
    YOUTUBE_SEARCH_CALLS_PER_DAY,
)

logger = logging.getLogger(__name__)

FEATURE_ID = "multistream"
MULTISTREAM_MAX = 5
PLATFORMS = ("goodgame", "vkplay", "youtube", "tiktok")

# Telegram equivalent of Chat Mini App status dots (live #eb0400 / offline #adadb8).
STATUS_ONLINE = "🔴"
STATUS_OFFLINE = "⚪"
STATUS_PLACEHOLDERS = (
    "goodgame_status",
    "vkplay_status",
    "youtube_status",
    "tiktok_status",
)
URL_PLACEHOLDERS = (
    "goodgame_url",
    "vkplay_url",
    "youtube_url",
    "tiktok_url",
)
MULTISTREAM_PLACEHOLDERS = STATUS_PLACEHOLDERS + URL_PLACEHOLDERS
_PLATFORM_STATUS_KEY = {
    "goodgame": "goodgame_status",
    "vkplay": "vkplay_status",
    "youtube": "youtube_status",
    "tiktok": "tiktok_status",
}
_PLATFORM_URL_KEY = {
    "goodgame": "goodgame_url",
    "vkplay": "vkplay_url",
    "youtube": "youtube_url",
    "tiktok": "tiktok_url",
}

_GG_HOSTS = frozenset({"goodgame.ru", "www.goodgame.ru", "goodgame.com", "www.goodgame.com"})
_VK_HOSTS = frozenset(
    {
        "live.vkvideo.ru",
        "www.live.vkvideo.ru",
        "vkplay.live",
        "www.vkplay.live",
        "live.vkplay.ru",
        "www.live.vkplay.ru",
    }
)
_YT_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)
# YouTube video ids are 11 chars of [A-Za-z0-9_-].
_YT_VIDEO_ID_RE = re.compile(r"^[\w-]{11}$")
_YT_VIDEO_PATH_HEADS = frozenset({"live", "embed", "shorts", "v"})
_TT_HOSTS = frozenset(
    {
        "tiktok.com",
        "www.tiktok.com",
        "m.tiktok.com",
    }
)
# TikTok api-live status: 4 = offline (same convention as Streamlink / TikTok web).
_TT_STATUS_OFFLINE = 4
# TikTok 429 is a short rate limit, not a daily quota. Pause grows per
# consecutive 429 and stays capped so a go-live alert is delayed by minutes,
# not by the YouTube-style 15 minute quota pause.
_TIKTOK_429_PAUSE_SEC = float(max(30, CHECK_INTERVAL))
_TIKTOK_429_PAUSE_CAP_SEC = 300.0
# 403 from this endpoint is an IP block, not a one-minute blip. Pause longer
# than 429 so go-live checks resume within a quarter hour after the block lifts.
_TIKTOK_403_PAUSE_SEC = 300.0
_TIKTOK_403_PAUSE_CAP_SEC = 900.0
_tiktok_lock = threading.Lock()
_tiktok_pause_until = 0.0
_tiktok_pause_label = "429"
_tiktok_consecutive_429 = 0
_tiktok_consecutive_403 = 0


class TikTokRateLimited(RuntimeError):
    """TikTok returned 429/403, or the pause after either is still open."""


def error_line_looks_like_youtube(line: str) -> bool:
    """True when a failed multistream line is a YouTube URL (hostname check)."""
    raw = (line or "").strip()
    if not raw:
        return False
    candidate = raw if "://" in raw else f"https://{raw}"
    host = (urlparse(candidate).hostname or "").lower()
    return host in _YT_HOSTS

_SESSION = requests.Session()
_SESSION.headers.update(
    {
        "User-Agent": "Mozilla/5.0 (compatible; MarfaTwitchTelegramBot/1.0)",
        "Accept": "application/json,text/html,*/*",
    }
)
_TIKTOK_PROXIES = (
    {"http": TIKTOK_PROXY_URL, "https": TIKTOK_PROXY_URL}
    if TIKTOK_PROXY_URL
    else None
)


@dataclass(frozen=True)
class MultistreamChannel:
    platform: str
    url: str
    channel_id: str
    label: str = ""


def parse_multistream_channels(raw: str | None) -> list[MultistreamChannel]:
    if not raw or not str(raw).strip():
        return []
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[MultistreamChannel] = []
    seen: set[tuple[str, str]] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        platform = str(item.get("platform") or "").strip().lower()
        url = str(item.get("url") or "").strip()
        channel_id = str(item.get("channel_id") or item.get("id") or "").strip()
        label = str(item.get("label") or "").strip()
        if platform not in PLATFORMS or not url or not channel_id:
            continue
        key = (platform, channel_id.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(
            MultistreamChannel(
                platform=platform,
                url=url,
                channel_id=channel_id,
                label=label or channel_id,
            )
        )
        if len(out) >= MULTISTREAM_MAX:
            break
    return out


def dump_multistream_channels(channels: list[MultistreamChannel] | None) -> str:
    cleaned = parse_multistream_channels(
        json.dumps(
            [
                {
                    "platform": c.platform,
                    "url": c.url,
                    "channel_id": c.channel_id,
                    "label": c.label,
                }
                for c in (channels or [])
            ],
            ensure_ascii=False,
        )
    )
    if not cleaned:
        return "[]"
    return json.dumps(
        [
            {
                "platform": c.platform,
                "url": c.url,
                "channel_id": c.channel_id,
                "label": c.label,
            }
            for c in cleaned
        ],
        ensure_ascii=False,
    )


def parse_multistream_url(text: str) -> MultistreamChannel | None:
    """Parse a single platform URL into a MultistreamChannel (may hit YouTube API)."""
    raw = (text or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host in _GG_HOSTS:
        return _parse_goodgame(parsed, raw)
    if host in _VK_HOSTS:
        return _parse_vkplay(parsed, raw)
    if host in _YT_HOSTS:
        return _parse_youtube(parsed, raw)
    if host in _TT_HOSTS:
        return _parse_tiktok(parsed, raw)
    return None


def parse_multistream_lines(text: str) -> tuple[list[MultistreamChannel], list[str]]:
    """Parse multiline input. Returns (ok_channels, error_lines)."""
    channels: list[MultistreamChannel] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        ch = parse_multistream_url(line)
        if ch is None:
            errors.append(line)
            continue
        key = (ch.platform, ch.channel_id.lower())
        if key in seen:
            continue
        seen.add(key)
        channels.append(ch)
        if len(channels) >= MULTISTREAM_MAX:
            break
    return channels, errors


def all_channels_online(channels: list[MultistreamChannel]) -> bool:
    """Synchronous one-shot check: True iff every channel is currently live."""
    if not channels:
        return True
    for ch in channels:
        try:
            if not _is_online(ch, fresh=True):
                return False
        except Exception:
            logger.exception(
                "Multistream check failed platform=%s id=%s", ch.platform, ch.channel_id
            )
            return False
    return True


def status_placeholders(
    raw: str | None,
    template: str | None = None,
) -> dict[str, str]:
    """Alias for multistream_placeholders (status + stream URL tokens)."""
    return multistream_placeholders(raw, template)


def multistream_placeholders(
    raw: str | None,
    template: str | None = None,
) -> dict[str, str]:
    """Map status (🔴/⚪/—) and current-stream URL placeholders for the alert template.

    Unconfigured platforms stay «—». Only platforms mentioned in the template
    (or all if template is omitted) are resolved / live-checked.
    """
    text = template or ""
    needed_status = [
        key
        for key in STATUS_PLACEHOLDERS
        if not text or f"{{{key}}}" in text
    ]
    needed_url = [
        key for key in URL_PLACEHOLDERS if not text or f"{{{key}}}" in text
    ]
    out = {key: "—" for key in MULTISTREAM_PLACEHOLDERS}
    if not needed_status and not needed_url:
        return out
    by_platform = {c.platform: c for c in parse_multistream_channels(raw)}
    for platform in PLATFORMS:
        status_key = _PLATFORM_STATUS_KEY[platform]
        url_key = _PLATFORM_URL_KEY[platform]
        want_status = status_key in needed_status
        want_url = url_key in needed_url
        if not want_status and not want_url:
            continue
        ch = by_platform.get(platform)
        if ch is None:
            continue
        # URL-only for GG/VK/TikTok: channel live page is the stream link — no probe.
        if want_url and not want_status and platform != "youtube":
            out[url_key] = _canonical_stream_url(ch)
            continue
        try:
            online, stream_url = _live_state(ch, fresh=True)
        except Exception as exc:
            if not isinstance(exc, TikTokRateLimited):
                logger.exception(
                    "Multistream placeholder failed platform=%s id=%s",
                    ch.platform,
                    ch.channel_id,
                )
            online, stream_url = False, _canonical_stream_url(ch)
        if want_status:
            out[status_key] = STATUS_ONLINE if online else STATUS_OFFLINE
        if want_url:
            out[url_key] = stream_url or _canonical_stream_url(ch)
    return out


def _canonical_stream_url(ch: MultistreamChannel) -> str:
    if ch.platform == "tiktok":
        return f"https://www.tiktok.com/@{ch.channel_id}/live"
    if ch.platform == "youtube":
        return f"https://www.youtube.com/channel/{ch.channel_id}/live"
    return (ch.url or "").strip()


def _live_state(ch: MultistreamChannel, *, fresh: bool = False) -> tuple[bool, str]:
    """Return (online, current_stream_url). URL falls back to canonical live page.

    ``fresh`` asks for a new probe instead of the cached YouTube answer, for a
    one-shot decision such as the multistream gate.
    """
    canon = _canonical_stream_url(ch)
    if ch.platform == "goodgame":
        return _goodgame_online(ch.channel_id), canon
    if ch.platform == "vkplay":
        return _vkplay_online(ch.channel_id), canon
    if ch.platform == "youtube":
        video_id = _youtube_live_video_id(ch.channel_id, fresh=fresh)
        if video_id:
            return True, f"https://www.youtube.com/watch?v={video_id}"
        return False, canon
    if ch.platform == "tiktok":
        online = _tiktok_online(ch.channel_id)
        return online, canon
    return False, canon


def _is_online(ch: MultistreamChannel, *, fresh: bool = False) -> bool:
    try:
        online, _ = _live_state(ch, fresh=fresh)
        return online
    except Exception:
        return False


def _parse_goodgame(parsed, raw: str) -> MultistreamChannel | None:
    parts = [unquote(p) for p in (parsed.path or "").split("/") if p]
    # /channel/login or /login or /api/... skip
    login = ""
    if parts and parts[0].lower() == "channel" and len(parts) >= 2:
        login = parts[1]
    elif parts and parts[0].lower() not in ("api", "embed", "clip", "clips"):
        login = parts[0]
    login = login.strip()
    if not login or len(login) > 64:
        return None
    canon = f"https://goodgame.ru/{login}"
    return MultistreamChannel(
        platform="goodgame", url=canon, channel_id=login, label=login
    )


def _parse_vkplay(parsed, raw: str) -> MultistreamChannel | None:
    parts = [unquote(p) for p in (parsed.path or "").split("/") if p]
    if not parts:
        return None
    slug = parts[0].strip()
    if not slug or slug.lower() in ("app", "api", "record", "clip"):
        return None
    if not re.fullmatch(r"[\w.\-]{2,64}", slug, re.UNICODE):
        return None
    host = (parsed.hostname or "live.vkvideo.ru").lower()
    if host.startswith("www."):
        host = host[4:]
    canon = f"https://{host}/{slug}"
    return MultistreamChannel(
        platform="vkplay", url=canon, channel_id=slug, label=slug
    )


def _parse_tiktok(parsed, raw: str) -> MultistreamChannel | None:
    parts = [unquote(p) for p in (parsed.path or "").split("/") if p]
    if not parts:
        return None
    handle = parts[0]
    if not handle.startswith("@") or len(handle) < 2:
        return None
    unique = handle.lstrip("@").strip()
    if not re.fullmatch(r"[\w.\-]{2,64}", unique, re.UNICODE):
        return None
    # Skip reserved path segments mistaken for handles.
    if unique.lower() in ("live", "video", "music", "tag", "explore", "foryou"):
        return None
    canon = f"https://www.tiktok.com/@{unique}/live"
    return MultistreamChannel(
        platform="tiktok",
        url=canon,
        channel_id=unique,
        label=f"@{unique}",
    )


def _parse_youtube(parsed, raw: str) -> MultistreamChannel | None:
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    parts = [unquote(p) for p in path.split("/") if p]
    channel_id = ""
    label = ""

    if host not in ("youtu.be", "www.youtu.be") and parts:
        head = parts[0].lower()
        if head == "channel" and len(parts) >= 2:
            channel_id = parts[1]
            label = channel_id
        elif head == "@" or (parts[0].startswith("@") and len(parts[0]) > 1):
            handle = parts[0].lstrip("@")
            resolved = _youtube_resolve_handle(handle)
            if not resolved:
                return None
            channel_id, label = resolved, f"@{handle}"
        elif head == "c" and len(parts) >= 2:
            resolved = _youtube_resolve_for_custom(parts[1])
            if not resolved:
                return None
            channel_id, label = resolved, parts[1]
        elif head == "user" and len(parts) >= 2:
            resolved = _youtube_resolve_username(parts[1])
            if not resolved:
                return None
            channel_id, label = resolved, parts[1]
        elif parts[0].startswith("UC") and len(parts[0]) >= 20:
            channel_id = parts[0]
            label = channel_id

    if not channel_id:
        # Share links like /live/{id}, /watch?v=, and youtu.be/{id} name a
        # video; resolve it to the channel the live alert actually tracks.
        vid = _youtube_video_id_from_parsed(parsed)
        if vid:
            resolved = _youtube_resolve_video(vid)
            if resolved:
                channel_id, label = resolved

    if not channel_id:
        return None

    if not re.fullmatch(r"UC[\w-]{20,}", channel_id):
        return None
    canon = f"https://www.youtube.com/channel/{channel_id}"
    return MultistreamChannel(
        platform="youtube",
        url=canon,
        channel_id=channel_id,
        label=label or channel_id,
    )


# search.list has its own daily bucket. Live checks use 1-unit methods, and the
# alert poll reuses a channel's last answer so a restart does not stampede quota.
_YOUTUBE_SEARCH_WINDOW_SEC = 86400.0
_YOUTUBE_LIVE_PROBE_MIN_INTERVAL_SEC = float(max(30, CHECK_INTERVAL))
_YOUTUBE_LIVE_UNITS_PER_PROBE = 2
# A 429 means the project quota is spent: retry with a growing pause and keep
# the last known state meanwhile. The project quota resets at midnight Pacific,
# which is 07:00 or 08:00 UTC, so a pause shorter than that only spends another
# denied call; 08:00 UTC is at or after the reset all year.
_YOUTUBE_QUOTA_PAUSE_SEC = 900.0
_YOUTUBE_QUOTA_RESET_UTC_HOUR = 8
_YOUTUBE_QUOTA_RESET_MARGIN_SEC = 300.0
# playlistItems.list and videos.list accept at most 50 ids, still 1 unit each.
_YOUTUBE_UPLOADS_MAX = 50


def _seconds_until_youtube_quota_reset() -> float:
    """Seconds until the next Pacific-midnight quota reset, plus a margin."""
    now = time.time()
    wait = _YOUTUBE_QUOTA_RESET_UTC_HOUR * 3600.0 - now % 86400.0
    if wait <= 0:
        wait += 86400.0
    return wait + _YOUTUBE_QUOTA_RESET_MARGIN_SEC


class YouTubeSearchQuotaExhausted(RuntimeError):
    """The YouTube search allowance has no room for another call right now."""


class YouTubeQuotaLimitHit(RuntimeError):
    """YouTube refused another call because the daily quota or local allowance is spent."""


# label -> unix time until which a PostHog quota alert was already sent
_youtube_quota_alerted_until: dict[str, float] = {}


def _note_youtube_quota_limit(label: str, *, reason: str, wait_sec: float) -> None:
    """Send one PostHog event and error-tracking issue per quota pause."""
    now = time.time()
    if _youtube_quota_alerted_until.get(label, 0.0) > now:
        return
    _youtube_quota_alerted_until[label] = now + max(float(wait_sec), 60.0)
    props = {
        "ops": "youtube_quota_limit",
        "bucket": label,
        "reason": reason,
        "wait_sec": int(max(wait_sec, 0.0)),
    }
    try:
        import analytics

        analytics.capture(None, "youtube_quota_limit", props)
        analytics.capture_exception(
            YouTubeQuotaLimitHit(f"YouTube {label} quota limit"),
            properties=props,
        )
    except Exception:
        logger.exception("YouTube quota PostHog alert failed")


class YouTubeSearchBudget:
    """Rolling one-day window over YouTube calls, kept across process restarts.

    Calls are counted on the wall clock over 24 hours so a deploy cannot reset
    the allowance while Google's daily quota is still spent. ``spend`` refuses
    the call before the network request, and a 429 pauses the window so a spent
    quota is not asked again every poll tick.
    """

    def __init__(self, *, label: str = "search") -> None:
        self._label = label
        self._calls: deque[float] = deque()
        self._pause_until = 0.0
        self._consecutive_429 = 0

    def _forget_old(self, now: float) -> None:
        horizon = now - _YOUTUBE_SEARCH_WINDOW_SEC
        while self._calls and self._calls[0] <= horizon:
            self._calls.popleft()

    def wait_seconds(self, limit: int) -> float:
        """Seconds until one more call fits in the window; 0 when it fits now."""
        now = time.time()
        if self._pause_until > now:
            return self._pause_until - now
        self._forget_old(now)
        if len(self._calls) < max(1, limit):
            return 0.0
        return max(0.001, self._calls[0] + _YOUTUBE_SEARCH_WINDOW_SEC - now)

    def spend(self, limit: int) -> None:
        wait = self.wait_seconds(limit)
        if wait > 0:
            _note_youtube_quota_limit(self._label, reason="allowance", wait_sec=wait)
            raise YouTubeSearchQuotaExhausted(
                f"YouTube {self._label} allowance spent: {len(self._calls)} call(s) "
                f"in 24h, room in {wait:.0f}s"
            )
        self._calls.append(time.time())
        _save_youtube_state()

    def succeeded(self) -> None:
        self._consecutive_429 = 0
        self._pause_until = 0.0
        _save_youtube_state()

    def got_429(self) -> None:
        self._consecutive_429 += 1
        pause = max(
            _YOUTUBE_QUOTA_PAUSE_SEC * (2 ** (self._consecutive_429 - 1)),
            _seconds_until_youtube_quota_reset(),
        )
        self._pause_until = time.time() + pause
        logger.warning(
            "YouTube %s quota 429 — pausing for %.0fs", self._label, pause
        )
        _note_youtube_quota_limit(self._label, reason="http_429", wait_sec=pause)
        _save_youtube_state()

    def snapshot(self) -> dict[str, Any]:
        return {
            "calls": list(self._calls),
            "pause_until": self._pause_until,
            "consecutive_429": self._consecutive_429,
        }

    def restore(self, raw: object) -> None:
        if not isinstance(raw, dict):
            return
        now = time.time()
        calls = raw.get("calls") or []
        self._calls = deque(
            float(ts)
            for ts in calls
            if isinstance(ts, (int, float)) and float(ts) > now - _YOUTUBE_SEARCH_WINDOW_SEC
        )
        try:
            self._pause_until = float(raw.get("pause_until") or 0.0)
        except (TypeError, ValueError):
            self._pause_until = 0.0
        try:
            self._consecutive_429 = int(raw.get("consecutive_429") or 0)
        except (TypeError, ValueError):
            self._consecutive_429 = 0


youtube_search_budget = YouTubeSearchBudget(label="search")
youtube_data_budget = YouTubeSearchBudget(label="data")
# channel id -> (wall-clock probe time, live video id, or None when offline)
youtube_live_cache: dict[str, tuple[float, str | None]] = {}
# channel id -> wall-clock time of its latest alert-poll probe, for the interval.
# One-shot gate probes (fresh=True) are not recorded: a channel the gate checks
# but the alert poll does not would otherwise stretch every polled channel's
# interval and hide short live streams.
_youtube_live_seen: dict[str, float] = {}
_youtube_uploads: dict[str, str] = {}
_youtube_state_loaded = False
_youtube_state_path_override: Path | None = None
_youtube_persist_enabled = True


def youtube_state_path() -> Path:
    if _youtube_state_path_override is not None:
        return _youtube_state_path_override
    return Path(DATABASE_PATH).resolve().parent / "youtube_quota_state.json"


def _save_youtube_state() -> None:
    if not _youtube_persist_enabled:
        return
    path = youtube_state_path()
    payload = {
        "search": youtube_search_budget.snapshot(),
        "data": youtube_data_budget.snapshot(),
        "live": {
            cid: {"at": at, "video_id": vid}
            for cid, (at, vid) in youtube_live_cache.items()
        },
        "uploads": dict(_youtube_uploads),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.warning("YouTube quota state was not saved", exc_info=True)


def load_youtube_state() -> None:
    """Restore search/data budgets and the last live answers after a restart."""
    global _youtube_state_loaded
    if _youtube_state_loaded:
        return
    _youtube_state_loaded = True
    if not _youtube_persist_enabled:
        return
    path = youtube_state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(raw, dict):
        return
    youtube_search_budget.restore(raw.get("search"))
    youtube_data_budget.restore(raw.get("data"))
    live = raw.get("live") or {}
    if isinstance(live, dict):
        for cid, item in live.items():
            if not isinstance(item, dict):
                continue
            try:
                at = float(item.get("at") or 0.0)
            except (TypeError, ValueError):
                continue
            vid = item.get("video_id")
            youtube_live_cache[str(cid)] = (at, str(vid) if vid else None)
    uploads = raw.get("uploads") or {}
    if isinstance(uploads, dict):
        for cid, playlist in uploads.items():
            if playlist:
                _youtube_uploads[str(cid)] = str(playlist)


def youtube_live_probe_interval(now: float) -> float:
    """Seconds between probes of one polled channel so the unit budget covers them."""
    horizon = now - _YOUTUBE_SEARCH_WINDOW_SEC
    for cid, seen in list(_youtube_live_seen.items()):
        if seen < horizon:
            del _youtube_live_seen[cid]
    channels = max(1, len(_youtube_live_seen))
    per_channel = (
        _YOUTUBE_SEARCH_WINDOW_SEC
        * channels
        * _YOUTUBE_LIVE_UNITS_PER_PROBE
        / max(1, YOUTUBE_DATA_UNITS_PER_DAY)
    )
    return max(_YOUTUBE_LIVE_PROBE_MIN_INTERVAL_SEC, per_channel)


def _youtube_api_get(path: str, params: dict[str, Any]) -> dict[str, Any] | None:
    load_youtube_state()
    key = (YOUTUBE_API_KEY or "").strip()
    if not key:
        logger.warning("YOUTUBE_API_KEY unset — cannot resolve/check YouTube multistream")
        return None
    budget = youtube_search_budget if path == "search" else youtube_data_budget
    limit = (
        YOUTUBE_SEARCH_CALLS_PER_DAY
        if path == "search"
        else YOUTUBE_DATA_UNITS_PER_DAY
    )
    budget.spend(limit)
    params = dict(params)
    params["key"] = key
    try:
        resp = _SESSION.get(
            f"https://www.googleapis.com/youtube/v3/{path}",
            params=params,
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning(
                "YouTube API %s HTTP %s: %s",
                path,
                resp.status_code,
                (resp.text or "")[:200],
            )
            if resp.status_code == 429:
                budget.got_429()
            return None
        budget.succeeded()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except YouTubeSearchQuotaExhausted:
        raise
    except Exception:
        logger.exception("YouTube API %s failed", path)
        return None


def _youtube_resolve_handle(handle: str) -> str | None:
    data = _youtube_api_get(
        "channels",
        {"part": "id", "forHandle": handle.lstrip("@")},
    )
    items = (data or {}).get("items") or []
    if items and isinstance(items[0], dict):
        cid = str(items[0].get("id") or "").strip()
        return cid or None
    return None


def _youtube_resolve_username(username: str) -> str | None:
    data = _youtube_api_get(
        "channels",
        {"part": "id", "forUsername": username},
    )
    items = (data or {}).get("items") or []
    if items and isinstance(items[0], dict):
        cid = str(items[0].get("id") or "").strip()
        return cid or None
    return None


def _youtube_resolve_video(video_id: str) -> tuple[str, str] | None:
    """Map a video id to (channel_id, channel_title) via videos.list (1 unit)."""
    vid = (video_id or "").strip()
    if not _YT_VIDEO_ID_RE.fullmatch(vid):
        return None
    data = _youtube_api_get("videos", {"part": "snippet", "id": vid})
    for item in (data or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "").strip() != vid:
            continue
        snippet = item.get("snippet") or {}
        if not isinstance(snippet, dict):
            snippet = {}
        cid = str(snippet.get("channelId") or "").strip()
        if not cid:
            return None
        title = str(snippet.get("channelTitle") or "").strip()
        return cid, title or cid
    return None


def _youtube_resolve_for_custom(custom: str) -> str | None:
    # Best-effort: search channels by exact custom URL name.
    try:
        data = _youtube_api_get(
            "search",
            {
                "part": "snippet",
                "type": "channel",
                "q": custom,
                "maxResults": 5,
            },
        )
    except YouTubeSearchQuotaExhausted:
        logger.warning(
            "YouTube search allowance spent — cannot resolve custom URL %s", custom
        )
        return None
    for item in (data or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        cid = str((item.get("id") or {}).get("channelId") or "").strip()
        title = str((item.get("snippet") or {}).get("title") or "")
        if cid and custom.lower() in title.lower().replace(" ", ""):
            return cid
    items = (data or {}).get("items") or []
    if items and isinstance(items[0], dict):
        cid = str((items[0].get("id") or {}).get("channelId") or "").strip()
        return cid or None
    return None


def _goodgame_online(login: str) -> bool:
    """True when the channel is live.

    Raises on transport / unexpected HTTP errors so external alert polling can
    keep the previous live state instead of treating a blip as offline.
    """
    url = f"https://goodgame.ru/api/4/users/{login}/stream"
    try:
        resp = _SESSION.get(url, timeout=12)
    except Exception:
        logger.exception("GoodGame status failed for %s", login)
        raise
    if resp.status_code == 404:
        # Fallback to legacy status API.
        return _goodgame_online_legacy(login)
    if resp.status_code != 200:
        logger.warning("GoodGame status HTTP %s for %s", resp.status_code, login)
        raise RuntimeError(f"GoodGame HTTP {resp.status_code}")
    data = resp.json()
    if isinstance(data, dict) and "online" in data:
        return bool(data.get("online"))
    return _goodgame_online_legacy(login)


def _goodgame_online_legacy(login: str) -> bool:
    resp = _SESSION.get(
        "https://goodgame.ru/api/getchannelstatus",
        params={"id": login, "fmt": "json"},
        timeout=12,
    )
    if resp.status_code != 200:
        logger.warning(
            "GoodGame legacy status HTTP %s for %s", resp.status_code, login
        )
        raise RuntimeError(f"GoodGame legacy HTTP {resp.status_code}")
    data = resp.json()
    # Response shape: { "<id>": { "status": "Live"|..., ... } } or list-like.
    if isinstance(data, dict):
        for val in data.values():
            if not isinstance(val, dict):
                continue
            status = str(val.get("status") or "").lower()
            if status in ("live", "online", "1", "true"):
                return True
            if val.get("online") is True:
                return True
    return False


def _vkplay_online(slug: str) -> bool:
    """True when the channel is live. Raises on transport / unexpected HTTP."""
    from stream_platforms import vkplay_official_online

    official = vkplay_official_online(slug)
    if official is not None:
        return official
    url = f"https://api.live.vkvideo.ru/v1/blog/{slug}/public_video_stream"
    resp = _SESSION.get(
        url,
        headers={"Referer": f"https://live.vkvideo.ru/{slug}"},
        timeout=12,
    )
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        logger.warning("VK Play status HTTP %s for %s", resp.status_code, slug)
        raise RuntimeError(f"VK Play HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("VK Play response is not an object")
    if data.get("error"):
        return False
    stream_data = data.get("data")
    if isinstance(stream_data, list):
        return len(stream_data) > 0
    if isinstance(stream_data, dict):
        return bool(stream_data)
    return False


def _youtube_uploads_playlist(channel_id: str) -> str | None:
    cached = _youtube_uploads.get(channel_id)
    if cached:
        return cached
    data = _youtube_api_get(
        "channels",
        {"part": "contentDetails", "id": channel_id},
    )
    if data is None:
        raise RuntimeError("YouTube live probe failed")
    items = data.get("items") or []
    if not items or not isinstance(items[0], dict):
        return None
    playlist = str(
        ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get(
            "uploads"
        )
        or ""
    ).strip()
    if playlist:
        _youtube_uploads[channel_id] = playlist
        _save_youtube_state()
    return playlist or None


def _youtube_video_is_live(video_id: str) -> bool:
    data = _youtube_api_get("videos", {"part": "snippet", "id": video_id})
    if data is None:
        raise RuntimeError("YouTube live probe failed")
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "").strip() != video_id:
            continue
        snippet = item.get("snippet") or {}
        return str(snippet.get("liveBroadcastContent") or "") == "live"
    return False


def _youtube_live_from_uploads(channel_id: str) -> str | None:
    """Return a live video id from recent uploads, or None when none is live.

    playlistItems.list and videos.list cost 1 unit each. A long broadcast can
    sit behind newer uploads, so the caller rechecks a known live id and uses
    search.list only when this channel has no saved answer yet.
    """
    playlist = _youtube_uploads_playlist(channel_id)
    if not playlist:
        raise RuntimeError("YouTube uploads playlist unavailable")
    listing = _youtube_api_get(
        "playlistItems",
        {
            "part": "contentDetails",
            "playlistId": playlist,
            "maxResults": _YOUTUBE_UPLOADS_MAX,
        },
    )
    if listing is None:
        raise RuntimeError("YouTube live probe failed")
    video_ids: list[str] = []
    for item in listing.get("items") or []:
        if not isinstance(item, dict):
            continue
        vid = str((item.get("contentDetails") or {}).get("videoId") or "").strip()
        if vid:
            video_ids.append(vid)
    if not video_ids:
        return None
    videos = _youtube_api_get(
        "videos",
        {"part": "snippet", "id": ",".join(video_ids)},
    )
    if videos is None:
        raise RuntimeError("YouTube live probe failed")
    for item in videos.get("items") or []:
        if not isinstance(item, dict):
            continue
        snippet = item.get("snippet") or {}
        if str(snippet.get("liveBroadcastContent") or "") == "live":
            vid = str(item.get("id") or "").strip()
            if vid:
                return vid
    return None


def _youtube_live_from_search(channel_id: str) -> str | None:
    data = _youtube_api_get(
        "search",
        {
            "part": "snippet",
            "channelId": channel_id,
            "type": "video",
            "eventType": "live",
            "maxResults": 1,
        },
    )
    if data is None:
        raise RuntimeError("YouTube live probe failed")
    items = data.get("items") or []
    if items and isinstance(items[0], dict):
        vid = str((items[0].get("id") or {}).get("videoId") or "").strip()
        return vid or None
    return None


def _youtube_live_video_id(channel_id: str, *, fresh: bool = False) -> str | None:
    """Return live video id, or None when the channel is offline.

    Reuses the last answer for `youtube_live_probe_interval` seconds. Raises
    when the YouTube API call fails so live-alert polling can keep the previous
    state instead of treating a blip as offline.
    """
    load_youtube_state()
    now = time.time()
    if not fresh:
        _youtube_live_seen[channel_id] = now
    cached = youtube_live_cache.get(channel_id)
    if (
        not fresh
        and cached is not None
        and now - cached[0] < youtube_live_probe_interval(now)
    ):
        return cached[1]
    known = cached is not None
    cached_vid = cached[1] if cached else None
    try:
        if cached_vid and _youtube_video_is_live(cached_vid):
            vid = cached_vid
        else:
            try:
                vid = _youtube_live_from_uploads(channel_id)
            except YouTubeSearchQuotaExhausted:
                raise
            except RuntimeError as exc:
                if "uploads playlist unavailable" not in str(exc):
                    raise
                # Some channels hide the uploads playlist; search.list still answers live.
                vid = _youtube_live_from_search(channel_id)
            else:
                # A live older than the uploads page is invisible until we have
                # seen it once. search.list runs only on that first look.
                if vid is None and not known:
                    vid = _youtube_live_from_search(channel_id)
    except YouTubeSearchQuotaExhausted as exc:
        if cached is not None:
            logger.debug("YouTube live probe deferred for %s: %s", channel_id, exc)
            return cached[1]
        raise RuntimeError("YouTube live probe deferred") from exc
    youtube_live_cache[channel_id] = (time.time(), vid)
    _save_youtube_state()
    return vid


def _youtube_online(channel_id: str) -> bool:
    return bool(_youtube_live_video_id(channel_id))


def _youtube_watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def youtube_video_id_from_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    except Exception:
        return ""
    return _youtube_video_id_from_parsed(parsed)


def _youtube_video_id_from_parsed(parsed) -> str:
    host = (parsed.hostname or "").lower()
    parts = [unquote(p) for p in (parsed.path or "").split("/") if p]
    vid = ""
    if host in ("youtu.be", "www.youtu.be"):
        vid = parts[0] if parts else ""
    elif parts and parts[0].lower() in _YT_VIDEO_PATH_HEADS and len(parts) >= 2:
        vid = parts[1]
    else:
        qs = parse_qs(parsed.query or "")
        vid = str((qs.get("v") or [""])[0] or "").strip()
    vid = (vid or "").strip()
    return vid if _YT_VIDEO_ID_RE.fullmatch(vid) else ""


def _youtube_thumbnail_url(snippet: dict) -> str:
    thumbs = snippet.get("thumbnails") if isinstance(snippet.get("thumbnails"), dict) else {}
    for key in ("maxres", "standard", "high", "medium", "default"):
        row = thumbs.get(key)
        if isinstance(row, dict):
            url = str(row.get("url") or "").strip()
            if url.startswith("https://") or url.startswith("http://"):
                return url
    return ""


def _youtube_video_snippet(video_id: str) -> dict[str, str] | None:
    vid = (video_id or "").strip()
    if not vid:
        return None
    # videos.list stays 1 quota unit with both parts.
    data = _youtube_api_get(
        "videos", {"part": "snippet,liveStreamingDetails", "id": vid}
    )
    if data is None:
        return None
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "").strip() != vid:
            continue
        snippet = item.get("snippet") or {}
        live = item.get("liveStreamingDetails") or {}
        if not isinstance(snippet, dict):
            snippet = {}
        if not isinstance(live, dict):
            live = {}
        viewers = str(live.get("concurrentViewers") or "").strip()
        return {
            "title": str(snippet.get("title") or "").strip(),
            "channel_title": str(snippet.get("channelTitle") or "").strip(),
            "thumbnail_url": _youtube_thumbnail_url(snippet),
            "started_at": str(live.get("actualStartTime") or "").strip(),
            "viewer_count": viewers,
            "language": str(
                snippet.get("defaultAudioLanguage")
                or snippet.get("defaultLanguage")
                or ""
            ).strip(),
        }
    return None


def _youtube_latest_past_broadcast(channel_id: str) -> str | None:
    """Newest finished broadcast id from recent uploads, or None."""
    try:
        playlist = _youtube_uploads_playlist(channel_id)
    except RuntimeError:
        playlist = None
    video_ids: list[str] = []
    if playlist:
        listing = _youtube_api_get(
            "playlistItems",
            {
                "part": "contentDetails",
                "playlistId": playlist,
                "maxResults": _YOUTUBE_UPLOADS_MAX,
            },
        )
        if listing is None:
            return None
        for item in listing.get("items") or []:
            if not isinstance(item, dict):
                continue
            vid = str((item.get("contentDetails") or {}).get("videoId") or "").strip()
            if vid:
                video_ids.append(vid)
    if video_ids:
        videos = _youtube_api_get(
            "videos",
            {"part": "liveStreamingDetails", "id": ",".join(video_ids)},
        )
        if videos is None:
            return None
        finished: set[str] = set()
        for item in videos.get("items") or []:
            if not isinstance(item, dict):
                continue
            details = item.get("liveStreamingDetails") or {}
            if not isinstance(details, dict) or not details:
                continue
            vid = str(item.get("id") or "").strip()
            if vid:
                finished.add(vid)
        for vid in video_ids:
            if vid in finished:
                return vid
        return None
    # Uploads playlist missing: completed-broadcast search is the documented fallback.
    try:
        data = _youtube_api_get(
            "search",
            {
                "part": "snippet",
                "channelId": channel_id,
                "type": "video",
                "eventType": "completed",
                "maxResults": 1,
            },
        )
    except YouTubeSearchQuotaExhausted:
        logger.warning(
            "YouTube search allowance spent — cannot load a past broadcast for %s",
            channel_id,
        )
        return None
    if data is None:
        return None
    items = data.get("items") or []
    if items and isinstance(items[0], dict):
        vid = str((items[0].get("id") or {}).get("videoId") or "").strip()
        return vid or None
    return None


def youtube_alert_broadcast(
    channel_id: str, *, allow_past: bool = False
) -> dict[str, str] | None:
    """Current live video, or the newest past broadcast when ``allow_past``.

    Used by the setup test alert so an offline YouTube channel still previews
    from a real stream. Live polling keeps the cheaper online check.
    """
    cid = (channel_id or "").strip()
    if not cid:
        return None
    live_id = None
    try:
        live_id = _youtube_live_video_id(cid, fresh=True)
    except Exception:
        logger.exception("YouTube live lookup failed for %s", cid)
        if not allow_past:
            return None
    video_id = live_id or (
        _youtube_latest_past_broadcast(cid) if allow_past else None
    )
    if not video_id:
        return None
    meta = _youtube_video_snippet(video_id) or {"title": "", "channel_title": ""}
    return {
        "video_id": video_id,
        "title": meta.get("title") or "",
        "channel_title": meta.get("channel_title") or "",
        "url": _youtube_watch_url(video_id),
        "live": "1" if live_id else "",
        "thumbnail_url": meta.get("thumbnail_url") or "",
        "started_at": meta.get("started_at") or "",
        "viewer_count": meta.get("viewer_count") or "",
        "language": meta.get("language") or "",
    }


_youtube_channel_card_cache: dict[str, tuple[float, dict[str, str]]] = {}
_YOUTUBE_CHANNEL_CARD_TTL_SEC = 60 * 60


def youtube_channel_card(channel_id: str) -> dict[str, str]:
    """Official channel title and subscriber count. Empty on miss."""
    cid = (channel_id or "").strip()
    if not cid:
        return {}
    now = time.time()
    cached = _youtube_channel_card_cache.get(cid)
    if cached and now - cached[0] < _YOUTUBE_CHANNEL_CARD_TTL_SEC:
        return dict(cached[1])
    data = _youtube_api_get(
        "channels", {"part": "snippet,statistics", "id": cid}
    )
    if data is None:
        return {}
    items = data.get("items") or []
    if not items or not isinstance(items[0], dict):
        return {}
    item = items[0]
    snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
    stats = (
        item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
    )
    card: dict[str, str] = {}
    title = str(snippet.get("title") or "").strip()
    if title:
        card["display_name"] = title
    if not stats.get("hiddenSubscriberCount"):
        raw = str(stats.get("subscriberCount") or "").strip()
        if raw.isdigit():
            card["followers"] = raw
    if card:
        _youtube_channel_card_cache[cid] = (now, dict(card))
    return card


def _tiktok_note_ok() -> None:
    global _tiktok_pause_until, _tiktok_pause_label
    global _tiktok_consecutive_429, _tiktok_consecutive_403
    with _tiktok_lock:
        _tiktok_pause_until = 0.0
        _tiktok_pause_label = "429"
        _tiktok_consecutive_429 = 0
        _tiktok_consecutive_403 = 0


def _tiktok_note_429() -> None:
    global _tiktok_pause_until, _tiktok_pause_label
    global _tiktok_consecutive_429, _tiktok_consecutive_403
    with _tiktok_lock:
        _tiktok_consecutive_429 += 1
        _tiktok_consecutive_403 = 0
        pause = min(
            _TIKTOK_429_PAUSE_SEC * (2 ** (_tiktok_consecutive_429 - 1)),
            _TIKTOK_429_PAUSE_CAP_SEC,
        )
        _tiktok_pause_until = time.monotonic() + pause
        _tiktok_pause_label = "429"
    logger.warning("TikTok HTTP 429 — pausing live checks for %.0fs", pause)


def _tiktok_note_403() -> None:
    global _tiktok_pause_until, _tiktok_pause_label
    global _tiktok_consecutive_429, _tiktok_consecutive_403
    with _tiktok_lock:
        _tiktok_consecutive_403 += 1
        _tiktok_consecutive_429 = 0
        pause = min(
            _TIKTOK_403_PAUSE_SEC * (2 ** (_tiktok_consecutive_403 - 1)),
            _TIKTOK_403_PAUSE_CAP_SEC,
        )
        _tiktok_pause_until = time.monotonic() + pause
        _tiktok_pause_label = "403"
    logger.warning("TikTok HTTP 403 — pausing live checks for %.0fs", pause)


def reset_tiktok_backoff_for_tests() -> None:
    _tiktok_note_ok()


def _tiktok_online(unique_id: str) -> bool:
    """True if the TikTok account is currently live.

    Gray area: TikTok has no public Live Status API. We call the same
    ``/api-live/user/room/`` JSON endpoint the TikTok web live page (and
    Streamlink) uses. Upgrade path: official TikTok Live API if shipped.

    Raises on transport / unexpected HTTP errors so live-alert polling can
    keep the previous state instead of treating a blip as offline.
    """
    uid = (unique_id or "").strip().lstrip("@")
    if not uid:
        return False
    with _tiktok_lock:
        paused = _tiktok_pause_until > time.monotonic()
        pause_label = _tiktok_pause_label
    if paused:
        raise TikTokRateLimited(f"TikTok HTTP {pause_label}")
    req_kwargs = {
        "params": {"aid": "1988", "sourceType": "54", "uniqueId": uid},
        "headers": {"Referer": f"https://www.tiktok.com/@{uid}/live"},
        "timeout": 12,
    }
    try:
        resp = _SESSION.get(
            "https://www.tiktok.com/api-live/user/room/",
            proxies=_TIKTOK_PROXIES,
            **req_kwargs,
        )
    except requests.RequestException as exc:
        if not _TIKTOK_PROXIES:
            # The proxy URL may carry credentials — keep it out of logs/PostHog.
            raise RuntimeError(
                f"TikTok request failed ({exc.__class__.__name__})"
            ) from None
        # Proxy down or unreachable: fall back to a direct request from the VPS.
        logger.warning(
            "TikTok proxy request failed (%s) for %s — retrying direct",
            exc.__class__.__name__,
            uid,
        )
        try:
            resp = _SESSION.get(
                "https://www.tiktok.com/api-live/user/room/",
                proxies=None,
                **req_kwargs,
            )
        except requests.RequestException as direct_exc:
            raise RuntimeError(
                f"TikTok request failed ({direct_exc.__class__.__name__})"
            ) from None
    if resp.status_code == 429:
        logger.warning("TikTok status HTTP 429 for %s", uid)
        _tiktok_note_429()
        raise TikTokRateLimited("TikTok HTTP 429")
    if resp.status_code == 403:
        # One pause covers every TikTok channel: the block is on the VPS IP.
        _tiktok_note_403()
        raise TikTokRateLimited("TikTok HTTP 403")
    if resp.status_code != 200:
        logger.warning("TikTok status HTTP %s for %s", resp.status_code, uid)
        raise RuntimeError(f"TikTok HTTP {resp.status_code}")
    _tiktok_note_ok()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("TikTok response is not an object")
    data = payload.get("data")
    if not isinstance(data, dict):
        return False
    live_room = data.get("liveRoom")
    status = None
    if isinstance(live_room, dict) and "status" in live_room:
        status = live_room.get("status")
    elif "status" in (data.get("user") or {}):
        status = (data.get("user") or {}).get("status")
    if status is None:
        return False
    try:
        return int(status) != _TT_STATUS_OFFLINE
    except (TypeError, ValueError):
        return False
