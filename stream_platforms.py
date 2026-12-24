"""Standalone live alerts for non-Twitch platforms (YouTube, TikTok, VK Play, GG, Kick)."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

import threading
import time
from base64 import b64encode

from config import (
    KICK_CLIENT_ID,
    KICK_CLIENT_SECRET,
    VKVIDEO_CLIENT_ID,
    VKVIDEO_CLIENT_SECRET,
)
from multistream import (
    MultistreamChannel,
    _GG_HOSTS,
    _SESSION,
    _TT_HOSTS,
    _VK_HOSTS,
    _YT_HOSTS,
    _canonical_stream_url,
    _live_state as _multistream_live_state,
    parse_multistream_url,
    youtube_alert_broadcast,
    youtube_channel_card,
    youtube_video_id_from_url,
    _youtube_video_snippet,
)

logger = logging.getLogger(__name__)

EXTERNAL_PLATFORMS = (
    "youtube",
    "tiktok",
    "vkplay",
    "goodgame",
    "kick",
)
# Official still frame: YouTube snippet thumbnail, Kick stream.thumbnail, VK preview_url.
EXTERNAL_PREVIEW_PLATFORMS = frozenset({"youtube", "kick", "vkplay"})
# Category name that can resolve a Twitch/IGDB cover. YouTube category is not a game.
EXTERNAL_COVER_PLATFORMS = frozenset({"kick", "vkplay"})

_KICK_HOSTS = frozenset({"kick.com", "www.kick.com"})

_EXTERNAL_HOSTS = (
    _GG_HOSTS
    | _VK_HOSTS
    | _YT_HOSTS
    | _TT_HOSTS
    | _KICK_HOSTS
)


def external_user_id(platform: str, channel_id: str) -> str:
    plat = (platform or "").strip().lower()
    cid = (channel_id or "").strip()
    return f"ext:{plat}:{cid}"


def parse_external_user_id(uid: str) -> tuple[str, str] | None:
    raw = (uid or "").strip()
    if not raw.startswith("ext:"):
        return None
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    platform, channel_id = parts[1].strip().lower(), parts[2].strip()
    if platform not in EXTERNAL_PLATFORMS or not channel_id:
        return None
    return platform, channel_id


def is_external_subscription(
    *,
    stream_platform: str | None = None,
    twitch_user_id: str | None = None,
) -> bool:
    plat = (stream_platform or "").strip().lower()
    if plat == "twitch_team":
        return False
    if plat and plat != "twitch":
        return True
    return bool(parse_external_user_id(twitch_user_id or ""))


def is_twitch_team_subscription(*, stream_platform: str | None = None) -> bool:
    return (stream_platform or "").strip().lower() == "twitch_team"


def looks_like_external_stream_url(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        host = (urlparse(candidate).hostname or "").lower()
    except Exception:
        return False
    return host in _EXTERNAL_HOSTS


def parse_external_stream_url(text: str) -> MultistreamChannel | None:
    """Parse a single non-Twitch stream URL (YouTube / TikTok / VK / GG / Kick)."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Reuse multistream parsers for GG / VK / YouTube / TikTok.
    ch = parse_multistream_url(raw)
    if ch is not None:
        return ch
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host in _KICK_HOSTS:
        return _parse_kick(parsed)
    return None


def external_live_state(ch: MultistreamChannel) -> tuple[bool, str]:
    """Return (online, stream_url) for an external channel."""
    if ch.platform in ("goodgame", "vkplay", "youtube", "tiktok"):
        return _multistream_live_state(ch)
    if ch.platform == "kick":
        online, live_url = _kick_live_state(ch.channel_id)
        return online, live_url or _canonical_external_url(ch)
    return False, _canonical_external_url(ch)


_TOKEN_LOCK = threading.Lock()
_kick_token = ""
_kick_token_expires = 0.0
_vk_token = ""
_vk_token_expires = 0.0


def kick_api_configured() -> bool:
    return bool(KICK_CLIENT_ID and KICK_CLIENT_SECRET)


def vkvideo_api_configured() -> bool:
    return bool(VKVIDEO_CLIENT_ID and VKVIDEO_CLIENT_SECRET)


def _cached_token(kind: str) -> str:
    global _kick_token, _kick_token_expires, _vk_token, _vk_token_expires
    now = time.time()
    with _TOKEN_LOCK:
        if kind == "kick" and _kick_token and now < _kick_token_expires:
            return _kick_token
        if kind == "vk" and _vk_token and now < _vk_token_expires:
            return _vk_token
    token, ttl = _fetch_app_token(kind)
    with _TOKEN_LOCK:
        expires = time.time() + max(60, ttl - 120)
        if kind == "kick":
            _kick_token = token
            _kick_token_expires = expires
        else:
            _vk_token = token
            _vk_token_expires = expires
    return token


def _fetch_app_token(kind: str) -> tuple[str, int]:
    if kind == "kick":
        resp = _SESSION.post(
            "https://id.kick.com/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": KICK_CLIENT_ID,
                "client_secret": KICK_CLIENT_SECRET,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
    else:
        basic = b64encode(
            f"{VKVIDEO_CLIENT_ID}:{VKVIDEO_CLIENT_SECRET}".encode()
        ).decode()
        resp = _SESSION.post(
            "https://api.live.vkvideo.ru/oauth/server/token",
            data={"grant_type": "client_credentials"},
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=15,
        )
    if resp.status_code != 200:
        raise RuntimeError(f"{kind} token HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"{kind} token response is not an object")
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise RuntimeError(f"{kind} token missing")
    ttl = data.get("expires_in") or data.get("expire_time") or 3600
    try:
        ttl_i = int(ttl)
    except (TypeError, ValueError):
        ttl_i = 3600
    return token, ttl_i


def _official_get(kind: str, url: str, params: dict):
    global _kick_token_expires, _vk_token_expires
    token = _cached_token(kind)
    resp = _SESSION.get(
        url,
        params=params,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=15,
    )
    if resp.status_code == 401:
        with _TOKEN_LOCK:
            if kind == "kick":
                _kick_token_expires = 0.0
            else:
                _vk_token_expires = 0.0
        token = _cached_token(kind)
        resp = _SESSION.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=15,
        )
    return resp


def _http_media_url(value) -> str:
    raw = str(value or "").strip()
    if raw.startswith("https://") or raw.startswith("http://"):
        return raw
    return ""


def _unix_started_at(value) -> str:
    try:
        ts = int(value or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kick_started_at(value) -> str:
    raw = str(value or "").strip()
    # Docs use year 0001 when the channel has no real start time.
    if not raw or raw.startswith("0001-01-01"):
        return ""
    return raw


def _viewer_count(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def kick_web_channel_snapshot(slug: str) -> dict:
    """Public Kick web API v2 channel snapshot (id, livestream, …)."""
    name = (slug or "").strip()
    if not name:
        return {}
    try:
        resp = _SESSION.get(
            f"https://kick.com/api/v2/channels/{name}",
            headers={
                "Accept": "application/json",
                "Referer": f"https://kick.com/{name}",
            },
            timeout=12,
        )
    except Exception:
        logger.warning("Kick web channel lookup failed slug=%s", name, exc_info=True)
        return {}
    if resp.status_code != 200:
        return {}
    data = resp.json()
    return data if isinstance(data, dict) else {}


def kick_web_thumbnail_url(slug: str, snapshot: dict | None = None) -> str:
    """Live frame that the Kick player uses (stream.thumbnail is null/broken)."""
    data = snapshot if isinstance(snapshot, dict) and snapshot else kick_web_channel_snapshot(slug)
    live = data.get("livestream") if isinstance(data, dict) else None
    channel_id = str((data or {}).get("id") or "").strip()
    if not isinstance(live, dict) or not channel_id.isdigit():
        return ""
    return f"https://web.kick.com/api/v1/channels/{channel_id}/thumbnail.jpeg"


def _kick_thumbnail_is_placeholder(url: str) -> bool:
    raw = (url or "").strip().lower()
    return not raw or "default-thumbnail-pictures" in raw or "/default" in raw


def kick_channel_info(slug: str) -> dict:
    """Official Kick channel snapshot. Empty dict when the slug is unknown."""
    name = (slug or "").strip()
    if not name or not kick_api_configured():
        return {}
    resp = _official_get(
        "kick", "https://api.kick.com/public/v1/channels", {"slug": name}
    )
    if resp.status_code == 404:
        return {}
    if resp.status_code != 200:
        raise RuntimeError(f"Kick HTTP {resp.status_code}")
    payload = resp.json()
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return {}
    row = rows[0]
    stream = row.get("stream") if isinstance(row.get("stream"), dict) else {}
    # Channel payload includes stream.key and stream.url (RTMPS) — never copy or log them.
    category = row.get("category") if isinstance(row.get("category"), dict) else {}
    display = str(row.get("slug") or name).strip() or name
    user_id = row.get("broadcaster_user_id")
    if user_id:
        try:
            ureq = _official_get(
                "kick", "https://api.kick.com/public/v1/users", {"id": user_id}
            )
            if ureq.status_code == 200:
                users = (ureq.json() or {}).get("data")
                if isinstance(users, list) and users and isinstance(users[0], dict):
                    display = str(users[0].get("name") or display).strip() or display
        except Exception:
            logger.exception("Kick user lookup failed slug=%s", name)
    info = {
        "online": bool(stream.get("is_live")),
        "slug": str(row.get("slug") or name).strip() or name,
        "display_name": display,
        "title": str(row.get("stream_title") or "").strip(),
        "game_name": str(category.get("name") or "").strip(),
        "url": f"https://kick.com/{str(row.get('slug') or name).strip() or name}",
        "started_at": _kick_started_at(stream.get("start_time")),
        "thumbnail_url": _http_media_url(stream.get("thumbnail")),
        "language": str(stream.get("language") or "").strip(),
    }
    if info["online"] and _kick_thumbnail_is_placeholder(info["thumbnail_url"]):
        web_thumb = kick_web_thumbnail_url(name)
        if web_thumb:
            info["thumbnail_url"] = web_thumb
    viewers = _viewer_count(stream.get("viewer_count"))
    if viewers is not None:
        info["viewer_count"] = viewers
    if "is_mature" in stream:
        info["is_mature"] = bool(stream.get("is_mature"))
    return info


def vkvideo_channel_info(slug: str) -> dict:
    """Official VK Video Live channel snapshot. Empty dict when unknown."""
    name = (slug or "").strip()
    if not name or not vkvideo_api_configured():
        return {}
    resp = _official_get(
        "vk",
        "https://apidev.live.vkvideo.ru/v1/channel",
        {"channel_url": name},
    )
    if resp.status_code == 404:
        return {}
    if resp.status_code != 200:
        raise RuntimeError(f"VK Video Live HTTP {resp.status_code}")
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    channel = data.get("channel") if isinstance(data.get("channel"), dict) else {}
    owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
    stream = data.get("stream") if isinstance(data.get("stream"), dict) else {}
    category = stream.get("category") if isinstance(stream.get("category"), dict) else {}
    channel_url = str(channel.get("url") or name).strip() or name
    nick = str(channel.get("nick") or owner.get("nick") or channel_url).strip()
    counters = stream.get("counters") if isinstance(stream.get("counters"), dict) else {}
    info = {
        "online": str(stream.get("status") or "").strip().lower() == "online",
        "slug": channel_url,
        "display_name": nick or channel_url,
        "title": str(stream.get("title") or "").strip(),
        "game_name": str(category.get("title") or "").strip(),
        "url": f"https://live.vkvideo.ru/{channel_url}",
        "stream_id": str(stream.get("id") or "").strip(),
        "started_at": _unix_started_at(stream.get("started_at")),
        "thumbnail_url": _http_media_url(stream.get("preview_url")),
    }
    viewers = _viewer_count(counters.get("viewers"))
    if viewers is not None:
        info["viewer_count"] = viewers
    return info


def vkvideo_latest_record(slug: str) -> dict:
    """Newest public stream record, or empty dict."""
    name = (slug or "").strip()
    if not name or not vkvideo_api_configured():
        return {}
    resp = _official_get(
        "vk",
        "https://apidev.live.vkvideo.ru/v1/stream_records",
        {"channel_url": name, "limit": 1},
    )
    if resp.status_code == 404:
        return {}
    if resp.status_code != 200:
        raise RuntimeError(f"VK Video Live records HTTP {resp.status_code}")
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get("stream_records") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return {}
    rec = rows[0]
    record_id = str(rec.get("id") or "").strip()
    if not record_id:
        return {}
    category = rec.get("category") if isinstance(rec.get("category"), dict) else {}
    counters = rec.get("counters") if isinstance(rec.get("counters"), dict) else {}
    info = {
        "id": record_id,
        "title": str(rec.get("title") or "").strip(),
        "game_name": str(category.get("title") or "").strip(),
        "url": f"https://live.vkvideo.ru/{name}/record/{record_id}",
        "started_at": _unix_started_at(rec.get("stream_started_at")),
        "thumbnail_url": _http_media_url(rec.get("preview_url")),
    }
    views = _viewer_count(counters.get("views"))
    if views is not None:
        info["viewer_count"] = views
    return info


def vkplay_official_online(slug: str) -> bool | None:
    """Official live flag, or None when the DevAPI app is not configured."""
    if not vkvideo_api_configured():
        return None
    info = vkvideo_channel_info(slug)
    return bool(info.get("online"))


def _copy_alert_fields(payload: dict, info: dict) -> dict:
    started = str(info.get("started_at") or "").strip()
    if started:
        payload["started_at"] = started
    if info.get("viewer_count") is not None:
        payload["viewer_count"] = info["viewer_count"]
    thumb = str(info.get("thumbnail_url") or "").strip()
    if thumb:
        payload["thumbnail_url"] = thumb
    language = str(info.get("language") or "").strip()
    if language:
        payload["language"] = language
    if "is_mature" in info:
        payload["is_mature"] = bool(info.get("is_mature"))
    return payload


def _stream_payload_from_info(info: dict, *, stream_id: str = "") -> dict:
    name = str(info.get("display_name") or info.get("slug") or "").strip()
    return _copy_alert_fields(
        {
            "id": stream_id or str(info.get("stream_id") or ""),
            "user_login": name,
            "user_name": name,
            "title": str(info.get("title") or ""),
            "game_name": str(info.get("game_name") or ""),
            "url": str(info.get("url") or ""),
            "type": "live",
            "started_at": "",
        },
        info,
    )


def kick_stream_payload(ch: MultistreamChannel) -> dict | None:
    """Live Kick fields from the official API. Offline channels return None.

    The public Kick API has no past-broadcast listing.
    """
    if ch.platform != "kick" or not kick_api_configured():
        return None
    info = kick_channel_info(ch.channel_id)
    if not info or not info.get("online"):
        return None
    return _stream_payload_from_info(info)


def vkplay_stream_payload(
    ch: MultistreamChannel, *, allow_past: bool = False
) -> dict | None:
    """Live VK stream, or the newest record when ``allow_past`` and offline."""
    if ch.platform != "vkplay" or not vkvideo_api_configured():
        return None
    info = vkvideo_channel_info(ch.channel_id)
    if info and info.get("online"):
        return _stream_payload_from_info(info)
    if not allow_past:
        return None
    rec = vkvideo_latest_record(ch.channel_id)
    if not rec:
        return None
    name = str((info or {}).get("display_name") or ch.label or ch.channel_id).strip()
    return _copy_alert_fields(
        {
            "id": rec.get("id") or "",
            "user_login": name,
            "user_name": name,
            "title": rec.get("title") or "",
            "game_name": rec.get("game_name") or "",
            "url": rec.get("url") or "",
            "type": "live",
            "started_at": "",
        },
        rec,
    )


def enrich_external_live_stream(ch: MultistreamChannel, stream: dict) -> dict:
    """Fill title, category, display name, and official live fields."""
    if not stream:
        return stream
    if ch.platform == "youtube":
        return enrich_youtube_live_stream(ch, stream)
    filled = None
    if ch.platform == "kick":
        filled = kick_stream_payload(ch)
        if not filled:
            web = kick_web_channel_snapshot(ch.channel_id)
            live = web.get("livestream") if isinstance(web, dict) else None
            if isinstance(live, dict) and live:
                category = (
                    live.get("category")
                    if isinstance(live.get("category"), dict)
                    else {}
                )
                filled = {
                    "title": str(live.get("session_title") or "").strip(),
                    "game_name": str(
                        category.get("name") or live.get("category_name") or ""
                    ).strip(),
                    "thumbnail_url": kick_web_thumbnail_url(ch.channel_id, web),
                }
                viewers = _viewer_count(live.get("viewer_count"))
                if viewers is not None:
                    filled["viewer_count"] = viewers
    elif ch.platform == "vkplay":
        filled = vkplay_stream_payload(ch, allow_past=False)
    if not filled:
        return stream
    out = dict(stream)
    for key in (
        "user_login",
        "user_name",
        "title",
        "game_name",
        "url",
        "started_at",
        "thumbnail_url",
        "language",
    ):
        val = str(filled.get(key) or "").strip()
        if val:
            out[key] = val
    # 0 viewers and is_mature False are real values, not missing fields.
    if filled.get("viewer_count") is not None:
        out["viewer_count"] = filled["viewer_count"]
    if "is_mature" in filled:
        out["is_mature"] = bool(filled.get("is_mature"))
    return out


def youtube_stream_payload(
    ch: MultistreamChannel, *, allow_past: bool = False
) -> dict[str, str] | None:
    """Stream-shaped fields for a YouTube channel: title, channel name, watch URL."""
    if ch.platform != "youtube":
        return None
    info = youtube_alert_broadcast(ch.channel_id, allow_past=allow_past)
    if not info:
        return None
    name = (info.get("channel_title") or ch.label or ch.channel_id or "").strip()
    payload = {
        "id": info.get("video_id") or "",
        "user_login": name,
        "user_name": name,
        "title": info.get("title") or "",
        "game_name": "",
        "url": info.get("url") or "",
        "type": "live",
        "started_at": "",
    }
    viewers = _viewer_count(info.get("viewer_count"))
    fields = {
        "started_at": str(info.get("started_at") or "").strip(),
        "thumbnail_url": str(info.get("thumbnail_url") or "").strip(),
        "language": str(info.get("language") or "").strip(),
    }
    if viewers is not None:
        fields["viewer_count"] = viewers
    return _copy_alert_fields(payload, fields)


def enrich_youtube_live_stream(ch: MultistreamChannel, stream: dict) -> dict:
    """Fill channel title and broadcast title on a live YouTube payload."""
    if ch.platform != "youtube" or not stream:
        return stream
    vid = youtube_video_id_from_url(str(stream.get("url") or ""))
    if not vid:
        filled = youtube_stream_payload(ch, allow_past=False)
        return filled or stream
    meta = _youtube_video_snippet(vid)
    if not meta:
        return stream
    out = dict(stream)
    name = (meta.get("channel_title") or "").strip()
    if name:
        out["user_login"] = name
        out["user_name"] = name
    title = (meta.get("title") or "").strip()
    if title:
        out["title"] = title
    out["url"] = f"https://www.youtube.com/watch?v={vid}"
    if not str(out.get("id") or "").startswith("ext:"):
        out["id"] = vid
    viewers = _viewer_count(meta.get("viewer_count"))
    fields = {
        "started_at": str(meta.get("started_at") or "").strip(),
        "thumbnail_url": str(meta.get("thumbnail_url") or "").strip(),
        "language": str(meta.get("language") or "").strip(),
    }
    if viewers is not None:
        fields["viewer_count"] = viewers
    return _copy_alert_fields(out, fields)


def is_external_online(ch: MultistreamChannel) -> bool:
    try:
        online, _ = external_live_state(ch)
        return online
    except Exception as exc:
        import multistream as ms

        if not isinstance(exc, ms.TikTokRateLimited):
            logger.exception(
                "External live check failed platform=%s id=%s",
                ch.platform,
                ch.channel_id,
            )
        return False


def external_channel_card(ch: MultistreamChannel | None) -> dict[str, str]:
    """Profile card for YouTube / TikTok alerts: display name and followers.

    YouTube prefers the official Data API. TikTok uses Oriane. Fetch only when
    an alert is rendered or sent — never from the live poll loop.
    """
    if ch is None or ch.platform not in ("youtube", "tiktok"):
        return {}
    if ch.platform == "youtube":
        card = youtube_channel_card(ch.channel_id)
        if card.get("display_name") or card.get("followers"):
            return card
    import oriane as oriane_mod

    if not oriane_mod.api_configured():
        return {}
    if ch.platform == "youtube":
        return oriane_mod.profile_card("youtube", platform_id=ch.channel_id)
    return oriane_mod.profile_card("tiktok", handle=ch.channel_id)


def channel_from_subscription(
    *,
    stream_platform: str,
    twitch_username: str,
    twitch_user_id: str,
    stream_url: str = "",
) -> MultistreamChannel | None:
    parsed = parse_external_user_id(twitch_user_id)
    platform = (stream_platform or "").strip().lower()
    channel_id = ""
    if parsed:
        platform, channel_id = parsed
    elif platform in EXTERNAL_PLATFORMS:
        channel_id = (twitch_username or "").strip().lstrip("@")
    if platform not in EXTERNAL_PLATFORMS or not channel_id:
        return None
    url = (stream_url or "").strip() or _default_url(platform, channel_id)
    label = (twitch_username or "").strip() or channel_id
    return MultistreamChannel(
        platform=platform, url=url, channel_id=channel_id, label=label
    )


def _canonical_external_url(ch: MultistreamChannel) -> str:
    if ch.platform in ("goodgame", "vkplay", "youtube", "tiktok"):
        return _canonical_stream_url(ch)
    return _default_url(ch.platform, ch.channel_id) or (ch.url or "")


def _default_url(platform: str, channel_id: str) -> str:
    cid = (channel_id or "").strip().lstrip("@")
    if platform == "kick":
        return f"https://kick.com/{cid}"
    if platform == "tiktok":
        return f"https://www.tiktok.com/@{cid}/live"
    if platform == "youtube":
        return f"https://www.youtube.com/channel/{cid}/live"
    if platform == "goodgame":
        return f"https://goodgame.ru/{cid}"
    if platform == "vkplay":
        return f"https://live.vkvideo.ru/{cid}"
    return ""


def _parse_kick(parsed) -> MultistreamChannel | None:
    parts = [unquote(p) for p in (parsed.path or "").split("/") if p]
    if not parts:
        return None
    slug = parts[0].strip()
    if not slug or slug.lower() in (
        "api",
        "categories",
        "category",
        "clips",
        "video",
        "videos",
        "search",
        "settings",
        "emotes",
    ):
        return None
    if not re.fullmatch(r"[\w.\-]{2,64}", slug, re.UNICODE):
        return None
    canon = f"https://kick.com/{slug}"
    return MultistreamChannel(
        platform="kick", url=canon, channel_id=slug, label=slug
    )


def _kick_live_state(slug: str) -> tuple[bool, str]:
    """Kick live flag. Official Public API when the app keys are set.

    Raises on transport / unexpected HTTP errors so callers can treat the
    result as unknown (do not flip live→offline on a blip).
    """
    name = (slug or "").strip()
    if not name:
        return False, ""
    if kick_api_configured():
        info = kick_channel_info(name)
        if not info:
            return False, f"https://kick.com/{name}"
        return bool(info.get("online")), str(info.get("url") or f"https://kick.com/{name}")
    resp = _SESSION.get(
        f"https://kick.com/api/v2/channels/{name}",
        headers={"Accept": "application/json", "Referer": f"https://kick.com/{name}"},
        timeout=12,
    )
    if resp.status_code == 404:
        return False, f"https://kick.com/{name}"
    if resp.status_code != 200:
        raise RuntimeError(f"Kick HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("Kick response is not an object")
    live = data.get("livestream")
    if live and isinstance(live, dict):
        return True, f"https://kick.com/{name}"
    return False, f"https://kick.com/{name}"
