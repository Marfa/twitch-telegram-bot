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
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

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


def vod_page_html(*, info: dict[str, Any], token: str, lang: str) -> bytes:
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
    page = f"""<!DOCTYPE html>
<html lang="{esc((lang or 'en')[:2])}">
<head>
<meta charset="utf-8">
<title>{esc(title)} — {esc(txt["watch"])}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<style>
body {{ margin:0; background:#0e0e10; color:#efeff1; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }}
.wrap {{ max-width:960px; margin:0 auto; padding:16px; }}
video {{ width:100%; background:#000; aspect-ratio:16/9; }}
h1 {{ font-size:20px; margin:12px 0 4px; }}
.meta {{ color:#adadb8; font-size:14px; }}
.meta a, .foot a {{ color:#bf94ff; }}
.bar {{ display:flex; gap:8px; align-items:center; margin:10px 0; flex-wrap:wrap; }}
select {{ background:#1f1f23; color:#efeff1; border:1px solid #343438; border-radius:6px; padding:6px 8px; }}
.foot {{ color:#84848c; font-size:13px; margin-top:12px; }}
</style>
</head>
<body>
<div class="wrap">
<video id="video" controls playsinline{poster_attr}></video>
<div class="bar">
<label for="quality">{esc(txt["quality"])}:</label>
<select id="quality"><option value="-1">{esc(txt["auto"])}</option></select>
</div>
<h1>{esc(title)}</h1>
<p class="meta">{channel_html} · ⏱ {esc(duration)}</p>
<p class="foot">{esc(txt["expires"])}
<a href="{original_url}" rel="noopener noreferrer">{esc(txt["via"])}</a> ·
{esc(txt["not_affiliated"])}</p>
</div>
<script src="{_HLS_JS_URL}"></script>
<script>
(function () {{
  var video = document.getElementById("video");
  var select = document.getElementById("quality");
  var src = location.pathname + "/master.m3u8";
  function tryPlay() {{
    var p = video.play();
    if (p && p.catch) p.catch(function () {{ video.muted = true; video.play().catch(function () {{}}); }});
  }}
  if (window.Hls && Hls.isSupported()) {{
    var hls = new Hls({{ maxBufferLength: 30 }});
    hls.loadSource(src);
    hls.attachMedia(video);
    hls.on(Hls.Events.MANIFEST_PARSED, function () {{
      var levels = hls.levels || [];
      var order = levels.map(function (lv, i) {{ return i; }}).sort(function (a, b) {{
        return (levels[b].height - levels[a].height) || (levels[b].bitrate - levels[a].bitrate);
      }});
      order.forEach(function (i) {{
        var lv = levels[i];
        var opt = document.createElement("option");
        opt.value = String(i);
        var fps = lv.frameRate && lv.frameRate > 31 ? Math.round(lv.frameRate) : "";
        opt.textContent = (lv.height ? lv.height + "p" + fps : lv.width + "x" + lv.height)
          + " · " + (lv.bitrate / 1000000).toFixed(2) + " Mbps" + (i === order[0] ? " (source)" : "");
        select.appendChild(opt);
      }});
      tryPlay();
    }});
    select.addEventListener("change", function () {{
      hls.currentLevel = parseInt(select.value, 10);
    }});
    var retries = 0;
    hls.on(Hls.Events.ERROR, function (_e, data) {{
      if (data && data.fatal && data.type === Hls.ErrorTypes.NETWORK_ERROR && retries < 5) {{
        retries++;
        setTimeout(function () {{ hls.startLoad(); }}, 1000 * retries);
      }}
    }});
  }} else if (video.canPlayType("application/vnd.apple.mpegurl")) {{
    video.src = src;
    video.addEventListener("loadedmetadata", tryPlay);
  }}
}})();
</script>
</body>
</html>
"""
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
