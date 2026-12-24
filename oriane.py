"""Oriane public profile cards for YouTube / TikTok alert placeholders.

Docs: https://connect.oriane.xyz/rest/docs
Auth: Authorization: Bearer <ORIANE_API_KEY>

Oriane reads public pages; it is not a platform API. Use it for TikTok
profile fields, and as a YouTube fallback when the Data API key is missing.
Do not poll it on the live-check loop — fetch only when an alert is sent.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from config import ORIANE_API_KEY

logger = logging.getLogger(__name__)

BASE_URL = "https://connect.oriane.xyz"
_TIMEOUT_SEC = 20
_CACHE_TTL_SEC = 60 * 60
_SESSION = requests.Session()
_SESSION.headers.update(
    {
        "Accept": "application/json",
        "User-Agent": "twitch-telegram-bot/oriane (+https://twitchbot.games)",
    }
)

# (platform, key) → (expires_at, card)
_cache: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}
_cache_lock = threading.Lock()


def api_configured() -> bool:
    return bool(ORIANE_API_KEY)


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ORIANE_API_KEY}"}


def _card_from_row(row: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(row, dict):
        return {}
    display = str(row.get("displayName") or "").strip()
    handle = str(row.get("handle") or "").strip().lstrip("@")
    followers = row.get("followersCount")
    out: dict[str, str] = {}
    if display:
        out["display_name"] = display
    elif handle:
        out["display_name"] = handle
    if followers is not None and str(followers).strip() != "":
        try:
            out["followers"] = str(int(followers))
        except (TypeError, ValueError):
            pass
    return out


def _cache_get(platform: str, key: str) -> dict[str, str] | None:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get((platform, key))
        if not hit:
            return None
        expires, card = hit
        if expires < now:
            _cache.pop((platform, key), None)
            return None
        return dict(card)


def _cache_put(platform: str, key: str, card: dict[str, str]) -> None:
    with _cache_lock:
        _cache[(platform, key)] = (time.monotonic() + _CACHE_TTL_SEC, dict(card))


def reset_cache_for_tests() -> None:
    with _cache_lock:
        _cache.clear()


def _post(path: str, body: dict[str, Any], query: str) -> dict[str, Any] | None:
    if not api_configured():
        return None
    try:
        resp = _SESSION.post(
            f"{BASE_URL}{path}?{query}",
            json=body,
            headers=_headers(),
            timeout=_TIMEOUT_SEC,
        )
    except requests.RequestException as exc:
        logger.warning("Oriane %s failed (%s)", path, exc.__class__.__name__)
        return None
    if resp.status_code >= 400:
        logger.warning("Oriane %s HTTP %s", path, resp.status_code)
        return None
    try:
        payload = resp.json()
    except ValueError:
        logger.warning("Oriane %s returned non-JSON", path)
        return None
    return payload if isinstance(payload, dict) else None


def _first_result(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    data = (payload or {}).get("data")
    if not isinstance(data, dict):
        return None
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return None
    row = results[0]
    return row if isinstance(row, dict) else None


def _search_body(
    platform: str, *, handle: str = "", platform_id: str = ""
) -> dict[str, Any] | None:
    filters: dict[str, Any] = {"platform": {"includes": [platform]}}
    if platform_id:
        filters["platformId"] = {
            "includes": [{"platform": platform, "platformId": platform_id}]
        }
    elif handle:
        filters["handle"] = {"exactMatch": {"values": [handle]}}
    else:
        return None
    return {"filters": filters}


def _acquire_body(
    platform: str, *, handle: str = "", platform_id: str = ""
) -> dict[str, Any] | None:
    return _search_body(platform, handle=handle, platform_id=platform_id)


def profile_card(
    platform: str, *, handle: str = "", platform_id: str = ""
) -> dict[str, str]:
    """Return display_name / followers for a public profile.

    Search is tried first (indexed). A miss falls through to acquire.
    Empty dict when the key is unset or the profile cannot be fetched.
    """
    plat = (platform or "").strip().lower()
    handle = (handle or "").strip().lstrip("@")
    platform_id = (platform_id or "").strip()
    cache_key = platform_id or handle
    if plat not in ("youtube", "tiktok") or not cache_key:
        return {}
    cached = _cache_get(plat, cache_key)
    if cached is not None:
        return cached
    if not api_configured():
        return {}
    body = _search_body(plat, handle=handle, platform_id=platform_id)
    if body is None:
        return {}
    row = _first_result(
        _post("/rest/profiles/search", body, "limit=1&projection=basic")
    )
    if row is None:
        acq = _acquire_body(plat, handle=handle, platform_id=platform_id)
        if acq is None:
            return {}
        row = _first_result(
            _post("/rest/profiles/acquire", acq, "limit=1&projection=basic")
        )
    card = _card_from_row(row)
    if card:
        _cache_put(plat, cache_key, card)
    return card
