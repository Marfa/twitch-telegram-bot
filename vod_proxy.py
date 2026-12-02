"""Proxy VOD (Premium ``vod_proxy``): watch public Twitch VODs via our VPS.

The user pastes a VOD link in the bot and gets a signed player page
``/vod/p/{token}`` valid for 24 hours. The page plays HLS through this server:
playlists are rewritten so segment requests also pass through us (Twitch CDN
sends ``Access-Control-Allow-Origin: https://www.twitch.tv``, so a browser on
our domain cannot fetch segments directly).

Gray area (accepted by the project owner, same class as the ``ai_clips`` GQL
exception in api-license-compliance): Helix has no VOD playback API, so the
playback token comes from the unofficial ``gql.twitch.tv``
``videoPlaybackAccessToken`` query with the public Twitch web Client-ID, then
``usher.ttvnw.net``. Only public VODs: sub-only / hidden VODs return a
forbidden token and are refused — we never ask for a user ``auth-token``.
Upgrade path: an official Twitch playback API, if one ever ships.

No transcoding and no quality cap: Twitch already renditions the VOD
(source/1080p60 down to 160p); the player offers every level. Segments are
streamed through chunk-by-chunk (never buffered whole), with a global
concurrency semaphore so viewers cannot starve the bot process.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import string
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse, urlsplit

import requests

logger = logging.getLogger(__name__)

FEATURE_ID = "vod_proxy"
PAGE_TTL_SEC = 24 * 3600

_GQL_URL = "https://gql.twitch.tv/gql"
# Public Twitch web Client-ID (embedded in every twitch.tv page; not our
# Helix app credentials and not a secret).
_WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
_DEVICE_ID = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

_VOD_ID_RE = re.compile(r"^\d{1,20}$")
_VOD_URL_RE = re.compile(
    r"(?:twitch\.tv/videos/|/videos/)(\d{1,20})(?:[/?#\s]|$)", re.IGNORECASE
)

# Upstream segment hosts we are willing to proxy (signed Twitch CDN URLs only).
_SEGMENT_HOST_SUFFIXES = (".ttvnw.net", ".cloudfront.net", ".jtvnw.net")

# One viewer pulls one segment every ~10s; 24 concurrent segment fetches is
# far above Premium demand while still protecting the bot's event loop host.
_SEGMENT_SEMAPHORE = threading.BoundedSemaphore(24)

_session = requests.Session()
_lock = threading.Lock()


class VodUnavailable(Exception):
    """VOD cannot be proxied: ``reason`` is not_found | forbidden | upstream."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_vod_id(text: str) -> str | None:
    """Extract a numeric VOD id from a twitch.tv/videos link (or a bare id)."""
    raw = (text or "").strip()
    if not raw:
        return None
    if _VOD_ID_RE.fullmatch(raw):
        return raw
    m = _VOD_URL_RE.search(raw)
    return m.group(1) if m else None


def format_duration(total_sec: int) -> str:
    sec = max(0, int(total_sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# ---------------------------------------------------------------------------
# Signed page tokens (stateless; survive restarts; no DB table needed)
# ---------------------------------------------------------------------------

def _hmac_key() -> bytes:
    from config import TELEGRAM_BOT_TOKEN, WEBAPP_TOKEN_KEY

    key = (WEBAPP_TOKEN_KEY or TELEGRAM_BOT_TOKEN or "vod-proxy-dev-key").strip()
    return key.encode("utf-8")


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(domain: str, payload_b64: str) -> str:
    msg = f"{domain}.{payload_b64}".encode("utf-8")
    return hmac.new(_hmac_key(), msg, hashlib.sha256).hexdigest()[:32]


def create_page_token(
    vod_id: str, owner_id: int, *, lang: str = "en", now: float | None = None
) -> str:
    """Signed bearer token for one player page; expires PAGE_TTL_SEC later."""
    if not _VOD_ID_RE.fullmatch(str(vod_id or "")):
        raise ValueError("bad vod id")
    ts = int(time.time() if now is None else now)
    payload = {
        "v": str(vod_id),
        "o": int(owner_id),
        "e": ts + PAGE_TTL_SEC,
        "l": (lang or "en")[:5],
    }
    payload_b64 = _b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    return f"{payload_b64}.{_sign('vod1', payload_b64)}"


def parse_page_token_detailed(
    token: str, *, now: float | None = None
) -> tuple[dict[str, Any] | None, bool]:
    """Return (payload, expired). Payload is None on bad signature/format."""
    raw = (token or "").strip()
    if not raw or raw.count(".") != 1 or len(raw) > 300:
        return None, False
    payload_b64, sig = raw.split(".", 1)
    if not hmac.compare_digest(_sign("vod1", payload_b64), sig):
        return None, False
    try:
        payload = json.loads(_b64decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, False
    if not isinstance(payload, dict) or not _VOD_ID_RE.fullmatch(
        str(payload.get("v") or "")
    ):
        return None, False
    ts = int(time.time() if now is None else now)
    try:
        expired = int(payload.get("e") or 0) <= ts
    except (TypeError, ValueError):
        return None, False
    return payload, expired


def parse_page_token(token: str, *, now: float | None = None) -> dict[str, Any] | None:
    payload, expired = parse_page_token_detailed(token, now=now)
    if payload is None or expired:
        return None
    return payload


# ---------------------------------------------------------------------------
# Signed segment references (prevents turning the proxy into an open proxy)
# ---------------------------------------------------------------------------

def encode_segment_ref(url: str) -> str:
    payload_b64 = _b64encode(url.encode("utf-8"))
    return f"{payload_b64}.{_sign('vodseg', payload_b64)}"


def decode_segment_ref(ref: str) -> str | None:
    raw = (ref or "").strip()
    if not raw or raw.count(".") != 1 or len(raw) > 4096:
        return None
    payload_b64, sig = raw.split(".", 1)
    if not hmac.compare_digest(_sign("vodseg", payload_b64), sig):
        return None
    try:
        url = _b64decode(payload_b64).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower()
    if not any(host == s[1:] or host.endswith(s) for s in _SEGMENT_HOST_SUFFIXES):
        return None
    return url


def acquire_segment_slot() -> bool:
    return _SEGMENT_SEMAPHORE.acquire(blocking=False)


def release_segment_slot() -> None:
    try:
        _SEGMENT_SEMAPHORE.release()
    except ValueError:
        pass


# ---------------------------------------------------------------------------
# Twitch GQL (playback token + metadata) and usher playlists
# ---------------------------------------------------------------------------

def _gql(payload: dict[str, Any]) -> dict[str, Any]:
    resp = _session.post(
        _GQL_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Client-Id": _WEB_CLIENT_ID,
            "Content-Type": "text/plain; charset=UTF-8",
            "Origin": "https://www.twitch.tv",
            "Referer": "https://www.twitch.tv/",
            "Device-Id": _DEVICE_ID,
            "User-Agent": _UA,
        },
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


@dataclass
class _Playback:
    token_value: str
    signature: str
    variants: list[dict[str, Any]] = field(default_factory=list)
    cache_until: float = 0.0


_info_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_playback_cache: dict[str, _Playback] = {}
_variant_cache: dict[tuple[str, int], tuple[float, str]] = {}

_INFO_TTL_SEC = 600.0
_INFO_NEGATIVE_TTL_SEC = 60.0


def get_vod_info(vod_id: str) -> dict[str, Any] | None:
    """GQL video metadata, or None when the VOD does not exist. Cached."""
    vid = str(vod_id or "").strip()
    if not _VOD_ID_RE.fullmatch(vid):
        return None
    now = time.monotonic()
    with _lock:
        hit = _info_cache.get(vid)
        if hit and hit[0] > now:
            return hit[1]
    data = _gql(
        {
            "query": (
                "query($id: ID!) { video(id: $id) { id title lengthSeconds "
                "createdAt broadcast { id } "
                "owner { login displayName } game { displayName } "
                "thumbnailURLs(height: 360, width: 640) } }"
            ),
            "variables": {"id": vid},
        }
    )
    video = ((data.get("data") or {}).get("video")) if isinstance(data, dict) else None
    info: dict[str, Any] | None = None
    if isinstance(video, dict) and video.get("id"):
        owner = video.get("owner") or {}
        thumbs = video.get("thumbnailURLs") or []
        info = {
            "vod_id": vid,
            "title": str(video.get("title") or "").strip(),
            "login": str(owner.get("login") or "").strip().lower(),
            "display_name": str(
                owner.get("displayName") or owner.get("login") or ""
            ).strip(),
            "game": str((video.get("game") or {}).get("displayName") or "").strip(),
            "stream_id": str((video.get("broadcast") or {}).get("id") or ""),
            "created_at": _iso_to_ts(video.get("createdAt")),
            "duration_sec": int(video.get("lengthSeconds") or 0),
            "thumbnail": str(thumbs[0]) if thumbs else "",
        }
    ttl = _INFO_TTL_SEC if info else _INFO_NEGATIVE_TTL_SEC
    with _lock:
        _info_cache[vid] = (time.monotonic() + ttl, info)
    return info


def _fetch_playback_token(vod_id: str) -> tuple[str, str, float]:
    """Return (token_value, signature, expires_unix). Raises VodUnavailable."""
    data = _gql(
        {
            "operationName": "PlaybackAccessToken",
            "query": (
                "query PlaybackAccessToken($vodID: ID!, $playerType: String!) { "
                "videoPlaybackAccessToken(id: $vodID, params: {platform: \"web\", "
                "playerBackend: \"mediaplayer\", playerType: $playerType}) "
                "{ value signature authorization { isForbidden forbiddenReasonCode } } }"
            ),
            "variables": {"vodID": str(vod_id), "playerType": "site"},
        }
    )
    tok = ((data.get("data") or {}).get("videoPlaybackAccessToken")) or {}
    auth = tok.get("authorization") or {}
    if auth.get("isForbidden") or not tok.get("value") or not tok.get("signature"):
        raise VodUnavailable("forbidden")
    expires = 0.0
    try:
        expires = float(json.loads(tok["value"]).get("expires") or 0)
    except (ValueError, TypeError, AttributeError):
        expires = 0.0
    return str(tok["value"]), str(tok["signature"]), expires


def _parse_master(master_text: str, master_url: str) -> list[dict[str, Any]]:
    variants: list[dict[str, Any]] = []
    lines = master_text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:") or i + 1 >= len(lines):
            continue
        uri = lines[i + 1].strip()
        if not uri or uri.startswith("#"):
            continue

        def _attr(name: str) -> str:
            m = re.search(rf"{name}=(\"[^\"]*\"|[^,]*)", line)
            return m.group(1).strip('"') if m else ""

        try:
            bandwidth = int(_attr("BANDWIDTH") or 0)
        except ValueError:
            bandwidth = 0
        variants.append(
            {
                "bandwidth": bandwidth,
                "resolution": _attr("RESOLUTION"),
                "codecs": _attr("CODECS"),
                "frame_rate": _attr("FRAME-RATE"),
                "uri": urljoin(master_url, uri),
            }
        )
    return variants


def get_playback(vod_id: str, *, force: bool = False) -> _Playback:
    """Playback token + variant list for a public VOD (cached ~1h)."""
    vid = str(vod_id or "").strip()
    now = time.monotonic()
    if not force:
        with _lock:
            hit = _playback_cache.get(vid)
            if hit and hit.cache_until > now:
                return hit
    token_value, signature, expires = _fetch_playback_token(vid)
    usher_url = f"https://usher.ttvnw.net/vod/{vid}.m3u8?" + urlencode(
        {
            "allow_source": "true",
            "playlist_include_framerate": "true",
            "reassignments_supported": "true",
            # avc1 only: browsers cannot play AV1/HEVC renditions everywhere.
            # This is codec selection, not a quality cap — source stays.
            "supported_codecs": "avc1",
            "sig": signature,
            "token": token_value,
            "player_backend": "mediaplayer",
            "platform": "web",
        }
    )
    resp = _session.get(
        usher_url,
        headers={"User-Agent": _UA, "Referer": "https://www.twitch.tv/"},
        timeout=20,
    )
    if resp.status_code in (401, 403):
        raise VodUnavailable("forbidden")
    resp.raise_for_status()
    variants = _parse_master(resp.text, usher_url)
    if not variants:
        raise VodUnavailable("upstream")
    cache_until = now + 3600.0
    if expires:
        # Never cache past (token expiry - 5 min); expires is wall-clock.
        cache_until = min(cache_until, now + max(0.0, expires - time.time() - 300.0))
    playback = _Playback(
        token_value=token_value,
        signature=signature,
        variants=variants,
        cache_until=cache_until,
    )
    with _lock:
        _playback_cache[vid] = playback
    return playback


def validate_vod(vod_id: str) -> dict[str, Any]:
    """Info for a playable public VOD. Raises VodUnavailable otherwise."""
    info = get_vod_info(vod_id)
    if info is None:
        raise VodUnavailable("not_found")
    get_playback(vod_id)  # raises forbidden / upstream
    return info


def build_master_playlist(vod_id: str, base_path: str) -> str:
    """Master playlist pointing at our per-variant endpoints (no cap)."""
    playback = get_playback(vod_id)
    out = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for idx, var in enumerate(playback.variants):
        attrs = [f"BANDWIDTH={int(var.get('bandwidth') or 0)}"]
        if var.get("resolution"):
            attrs.append(f"RESOLUTION={var['resolution']}")
        if var.get("codecs"):
            attrs.append(f"CODECS=\"{var['codecs']}\"")
        if var.get("frame_rate"):
            attrs.append(f"FRAME-RATE={var['frame_rate']}")
        out.append("#EXT-X-STREAM-INF:" + ",".join(attrs))
        out.append(f"{base_path}/v/{idx}.m3u8")
    return "\n".join(out) + "\n"


_URI_IN_TAG_RE = re.compile(r'URI="([^"]+)"')


def rewrite_variant_playlist(text: str, variant_url: str, seg_prefix: str) -> str:
    """Rewrite segment (and MAP/KEY) URIs in a variant playlist to our proxy."""

    def _proxied(raw_uri: str) -> str:
        return seg_prefix + encode_segment_ref(urljoin(variant_url, raw_uri))

    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("#") and 'URI="' in line:
            out.append(
                _URI_IN_TAG_RE.sub(lambda m: f'URI="{_proxied(m.group(1))}"', line)
            )
        elif line and not line.startswith("#"):
            out.append(_proxied(line.strip()))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def build_variant_playlist(vod_id: str, idx: int, seg_prefix: str) -> str:
    playback = get_playback(vod_id)
    if idx < 0 or idx >= len(playback.variants):
        raise IndexError(idx)
    now = time.monotonic()
    key = (str(vod_id), idx)
    with _lock:
        hit = _variant_cache.get(key)
        if hit and hit[0] > now:
            upstream_text = hit[1]
        else:
            upstream_text = ""
    if not upstream_text:
        variant_url = str(playback.variants[idx]["uri"])
        resp = _session.get(
            variant_url,
            headers={"User-Agent": _UA, "Referer": "https://www.twitch.tv/"},
            timeout=20,
        )
        if resp.status_code in (401, 403):
            # Playback token may have rotated; refresh once and retry.
            playback = get_playback(vod_id, force=True)
            variant_url = str(playback.variants[idx]["uri"])
            resp = _session.get(
                variant_url,
                headers={"User-Agent": _UA, "Referer": "https://www.twitch.tv/"},
                timeout=20,
            )
        resp.raise_for_status()
        upstream_text = resp.text
        with _lock:
            _variant_cache[key] = (now + 600.0, upstream_text)
    variant_url = str(playback.variants[idx]["uri"])
    return rewrite_variant_playlist(upstream_text, variant_url, seg_prefix)


def open_segment(url: str) -> requests.Response:
    """Open an upstream segment stream. Caller streams, closes, releases slot."""
    return _session.get(
        url,
        headers={"User-Agent": _UA, "Referer": "https://www.twitch.tv/"},
        timeout=(10, 60),
        stream=True,
    )


# ---------------------------------------------------------------------------
# Player page
# ---------------------------------------------------------------------------

_PAGE_TEXT = {
    "en": {
        "watch": "Watch VOD",
        "quality": "Quality",
        "auto": "Auto",
        "theatre": "Theatre mode",
        "chapters": "Categories",
        "created_with": "This page was created with the ",
        "expires": "This page link is valid for 24 hours from creation.",
        "via": "Video from Twitch.tv — watch the original",
        "not_affiliated": "Not affiliated with Twitch.",
        "unavailable": "This VOD is unavailable.",
        "expired": "This viewing link has expired. Ask the bot for a new one.",
    },
    "ru": {
        "watch": "Смотреть VOD",
        "quality": "Качество",
        "auto": "Авто",
        "theatre": "Режим кинотеатра",
        "chapters": "Категории",
        "created_with": "Страница создана с помощью бота ",
        "expires": "Ссылка на эту страницу действует 24 часа с момента создания.",
        "via": "Видео с Twitch.tv — смотреть оригинал",
        "not_affiliated": "Не аффилировано с Twitch.",
        "unavailable": "Этот VOD недоступен.",
        "expired": "Ссылка на просмотр истекла. Запросите новую у бота.",
    },
    "uk": {
        "watch": "Дивитися VOD",
        "quality": "Якість",
        "auto": "Авто",
        "theatre": "Режим кінотеатру",
        "chapters": "Категорії",
        "created_with": "Цю сторінку створено за допомогою бота ",
        "expires": "Посилання на цю сторінку діє 24 години з моменту створення.",
        "via": "Відео з Twitch.tv — дивитися оригінал",
        "not_affiliated": "Не афілійовано з Twitch.",
        "unavailable": "Цей VOD недоступний.",
        "expired": "Посилання на перегляд минуло. Запросіть нове у бота.",
    },
    "it": {
        "watch": "Guarda VOD",
        "quality": "Qualità",
        "auto": "Auto",
        "theatre": "Modalità cinema",
        "chapters": "Categorie",
        "created_with": "Questa pagina è stata creata con il bot ",
        "expires": "Il link a questa pagina è valido per 24 ore dalla creazione.",
        "via": "Video da Twitch.tv — guarda l'originale",
        "not_affiliated": "Non affiliato a Twitch.",
        "unavailable": "Questo VOD non è disponibile.",
        "expired": "Il link di visione è scaduto. Chiedine uno nuovo al bot.",
    },
}

_HLS_JS_URL = "https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js"


def page_text(lang: str) -> dict[str, str]:
    return _PAGE_TEXT.get((lang or "en")[:2].lower(), _PAGE_TEXT["en"])


def _iso_to_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_STORYBOARD_CACHE_TTL_SEC = 3600
_storyboard_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def _fetch_storyboard(vod_id: str) -> dict[str, Any] | None:
    """Twitch seek-preview storyboard (sprite sheets), "high" preferred.

    Twitch serves it from the same per-VOD CDN directory as the segments:
    ``{vod_dir}storyboards/{vod_id}-info.json``. None when absent.
    """
    vid = str(vod_id or "").strip()
    now = time.monotonic()
    with _lock:
        hit = _storyboard_cache.get(vid)
        if hit and hit[0] > now:
            return hit[1]
    result: dict[str, Any] | None = None
    try:
        playback = get_playback(vid)
        if playback.variants:
            parts = urlsplit(playback.variants[0]["uri"])
            segs = [s for s in parts.path.split("/") if s]
            if len(segs) >= 2:
                info_url = (
                    f"{parts.scheme}://{parts.netloc}/"
                    + "/".join(segs[:-2])
                    + f"/storyboards/{vid}-info.json"
                )
                resp = _session.get(
                    info_url, headers={"User-Agent": _UA}, timeout=15
                )
                if resp.status_code == 200:
                    boards = resp.json()
                    if isinstance(boards, list) and boards:
                        pick = next(
                            (
                                b
                                for b in boards
                                if isinstance(b, dict)
                                and b.get("quality") == "high"
                            ),
                            boards[0],
                        )
                        if isinstance(pick, dict) and pick.get("images"):
                            result = {
                                "info_url": info_url,
                                "interval": int(pick.get("interval") or 0),
                                "width": int(pick.get("width") or 0),
                                "height": int(pick.get("height") or 0),
                                "cols": int(pick.get("cols") or 0),
                                "rows": int(pick.get("rows") or 0),
                                "count": int(pick.get("count") or 0),
                                "images": [
                                    str(i) for i in pick.get("images") or []
                                ],
                            }
    except Exception:
        logger.exception("vod storyboard fetch failed vod=%s", vid)
        result = None
    with _lock:
        _storyboard_cache[vid] = (now + _STORYBOARD_CACHE_TTL_SEC, result)
    return result


def build_storyboard_json(vod_id: str, seg_prefix: str) -> str | None:
    """Storyboard JSON for the player; sprite URLs routed via the seg proxy."""
    board = _fetch_storyboard(vod_id)
    if not board or not board["interval"] or not board["images"]:
        return None
    images = [
        seg_prefix + encode_segment_ref(urljoin(board["info_url"], name))
        for name in board["images"]
    ]
    return json.dumps(
        {
            "interval": board["interval"],
            "width": board["width"],
            "height": board["height"],
            "cols": board["cols"],
            "rows": board["rows"],
            "count": board["count"],
            "images": images,
        }
    )


def build_chapters(
    marks: Any,
    *,
    stream_start_ts: float | None,
    duration_sec: int,
    fallback_game: str = "",
) -> list[dict[str, Any]]:
    """Player chapters from the bot's own stream_category_marks.

    Coverage exists only for broadcasts the poller tracked live, and
    change offsets are poll-detection times. Returns [] unless at least
    one real category change is known — a single-category VOD gets no
    chapter UI.
    """
    if not marks or not duration_sec or duration_sec <= 0:
        return []

    def _get(mark: Any, key: str) -> Any:
        if isinstance(mark, dict):
            return mark.get(key)
        return getattr(mark, key, "")

    rows = []
    for mark in marks:
        ts = _iso_to_ts(_get(mark, "marked_at"))
        if ts is not None:
            rows.append((ts, mark))
    if not rows:
        return []
    t0 = stream_start_ts
    if t0 is None:
        starts = [ts for ts, m in rows if str(_get(m, "kind") or "") == "start"]
        t0 = min(starts) if starts else min(ts for ts, _m in rows)
    points: list[tuple[int, str]] = []
    has_change = False
    for ts, mark in sorted(rows, key=lambda r: r[0]):
        kind = str(_get(mark, "kind") or "")
        label = str(_get(mark, "game_name") or "").strip()
        offset = int(round(ts - float(t0)))
        if kind == "change":
            has_change = True
            prev = str(_get(mark, "prev_game_name") or "").strip()
            if prev and not points:
                points.append((0, prev))
            if label:
                points.append((max(0, offset), label))
        elif kind == "start" and label:
            points.append((max(0, offset), label))
    if not has_change:
        return []
    chapters: list[tuple[int, str]] = []
    for offset, label in sorted(points):
        if offset >= duration_sec:
            continue
        if chapters and offset == chapters[-1][0]:
            chapters[-1] = (offset, label)
            continue
        if chapters and offset < chapters[-1][0]:
            continue
        if chapters and chapters[-1][1] == label:
            continue
        chapters.append((offset, label))
    if len(chapters) < 2:
        return []
    if chapters[0][0] > 0:
        first_label = fallback_game.strip() or chapters[0][1]
        chapters[0] = (0, first_label)
    return [{"start": off, "label": label} for off, label in chapters]


def chapters_html(
    chapters: list[dict[str, Any]], *, duration_sec: int, heading: str
) -> str:
    """Server-rendered chapter strip + list for the player template."""
    if not chapters or duration_sec <= 0:
        return ""
    esc = html.escape
    segs: list[str] = []
    items: list[str] = []
    for i, ch in enumerate(chapters):
        start = int(ch.get("start") or 0)
        end = (
            int(chapters[i + 1].get("start") or 0)
            if i + 1 < len(chapters)
            else duration_sec
        )
        pct = max(0.0, (end - start) / duration_sec * 100)
        label = esc(str(ch.get("label") or ""))
        segs.append(
            f'<button type="button" class="chseg" data-start="{start}" '
            f'style="width:{pct:.2f}%" title="{label}"></button>'
        )
        items.append(
            f'<li><button type="button" class="chitem" data-start="{start}">'
            f'<span class="chtime">{esc(format_duration(start))}</span> '
            f"{label}</button></li>"
        )
    return (
        f'<h2 class="chhead">{esc(heading)}</h2>'
        f'<div class="chbar">{"".join(segs)}</div>'
        f'<ul class="chlist">{"".join(items)}</ul>'
    )


_TEMPLATE_PATH = Path(__file__).resolve().parent / "webapp" / "vod" / "player.html"
_template_cache: tuple[float, str] | None = None


def _load_player_template() -> str:
    """Player page template, re-read from disk when the file changes.

    On the VPS ``webapp/vod`` is bind-mounted read-only (like ``locales``),
    so page markup/text can be edited without rebuilding or restarting
    the bot; the mtime check picks the new version up on the next request.
    """
    global _template_cache
    try:
        mtime = _TEMPLATE_PATH.stat().st_mtime
    except OSError:
        if _template_cache is not None:
            return _template_cache[1]
        raise
    if _template_cache is None or _template_cache[0] != mtime:
        _template_cache = (mtime, _TEMPLATE_PATH.read_text(encoding="utf-8"))
    return _template_cache[1]

def vod_page_html(
    *,
    info: dict[str, Any],
    token: str,
    lang: str,
    chapters: list[dict[str, Any]] | None = None,
) -> bytes:
    txt = page_text(lang)
    esc = html.escape
    title = str(info.get("title") or txt["watch"])
    channel = str(info.get("display_name") or info.get("login") or "")
    login = str(info.get("login") or "")
    vod_id = str(info.get("vod_id") or "")
    duration = format_duration(int(info.get("duration_sec") or 0))
    poster = str(info.get("thumbnail") or "")
    poster_attr = f' poster="{esc(poster, quote=True)}"' if poster else ""
    channel_html = (
        f'<a href="https://www.twitch.tv/{esc(login, quote=True)}">{esc(channel)}</a>'
        if login
        else esc(channel)
    )
    original_url = f"https://www.twitch.tv/videos/{esc(vod_id, quote=True)}"
    page = _load_player_template()
    for key, value in {
        "%%LANG%%": esc((lang or "en")[:2]),
        "%%TITLE%%": esc(title),
        "%%WATCH%%": esc(txt["watch"]),
        "%%POSTER_ATTR%%": poster_attr,
        "%%QUALITY%%": esc(txt["quality"]),
        "%%AUTO%%": esc(txt["auto"]),
        "%%CHANNEL_HTML%%": channel_html,
        "%%DURATION%%": esc(duration),
        "%%VOD_ID%%": esc(vod_id, quote=True),
        "%%THEATRE%%": esc(txt["theatre"]),
        "%%CHAPTERS_HTML%%": chapters_html(
            chapters or [],
            duration_sec=int(info.get("duration_sec") or 0),
            heading=txt["chapters"],
        ),
        "%%CREATED_WITH%%": esc(txt["created_with"]),
        "%%EXPIRES%%": esc(txt["expires"]),
        "%%ORIGINAL_URL%%": original_url,
        "%%VIA%%": esc(txt["via"]),
        "%%NOT_AFFILIATED%%": esc(txt["not_affiliated"]),
        "%%HLS_JS_URL%%": _HLS_JS_URL,
    }.items():
        page = page.replace(key, value)
    return page.encode("utf-8")


def message_page_html(*, lang: str, message: str, title: str = "") -> bytes:
    txt = page_text(lang)
    esc = html.escape
    heading = title or txt["unavailable"]
    page = f"""<!DOCTYPE html>
<html lang="{esc((lang or 'en')[:2])}">
<head>
<meta charset="utf-8">
<title>{esc(heading)}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<style>
body {{ margin:0; background:#0e0e10; color:#efeff1; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }}
.wrap {{ max-width:640px; margin:15vh auto; padding:16px; text-align:center; }}
</style>
</head>
<body><div class="wrap"><h1>{esc(heading)}</h1><p>{esc(message)}</p></div></body>
</html>
"""
    return page.encode("utf-8")
