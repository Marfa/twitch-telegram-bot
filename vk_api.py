"""VK (VKontakte) Wall API — outbound-only alert autoposting.

Each subscription stores the user's own community access token (encrypted)
with the «Управление стеной» (wall) permission. ``groups.getById`` resolves
the community that owns the token; ``wall.post`` publishes alerts on that
community wall with ``from_group=1``. Never log the token.
"""
from __future__ import annotations

import logging
from typing import Any

import requests

from config import VK_API_VERSION

logger = logging.getLogger(__name__)

API_BASE = "https://api.vk.com/method"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "twitch-telegram-bot/vk"})

TOKEN_PREFIX = "vk1.a."
MIN_TOKEN_LEN = 40
MAX_POST_CHARS = 16000


class VkApiError(Exception):
    """VK API call failed; ``code`` is the VK error code when present."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def normalize_token(raw: object) -> str | None:
    """Community access token string, or None when it does not look valid."""
    text = str(raw or "").strip()
    if not text.startswith(TOKEN_PREFIX):
        return None
    if len(text) < MIN_TOKEN_LEN or any(ch.isspace() for ch in text):
        return None
    return text


def _parse_response(resp: requests.Response) -> Any:
    try:
        data = resp.json()
    except Exception as exc:
        raise VkApiError(
            f"invalid json status={resp.status_code}",
            status_code=resp.status_code,
        ) from exc
    if not isinstance(data, dict):
        raise VkApiError("invalid response", status_code=resp.status_code)
    err = data.get("error")
    if isinstance(err, dict):
        raise VkApiError(
            str(err.get("error_msg") or "vk error"),
            code=int(err.get("error_code") or 0) or None,
            status_code=resp.status_code,
        )
    if resp.status_code >= 400:
        raise VkApiError(f"http {resp.status_code}", status_code=resp.status_code)
    return data.get("response")


def _call(
    method: str,
    token: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: int = 15,
) -> Any:
    auth = (token or "").strip()
    if not auth:
        raise VkApiError("VK community token is missing", code=5)
    payload: dict[str, Any] = {
        "access_token": auth,
        "v": VK_API_VERSION,
    }
    if params:
        payload.update(params)
    try:
        resp = SESSION.post(f"{API_BASE}/{method}", data=payload, timeout=timeout)
    except requests.RequestException as exc:
        raise VkApiError(f"network error ({type(exc).__name__})") from exc
    return _parse_response(resp)


def resolve_community(token: str) -> dict[str, Any]:
    """Return the community that owns the token (``groups.getById``)."""
    res = _call("groups.getById", token)
    if isinstance(res, dict):
        groups = res.get("groups")
        if isinstance(groups, list) and groups:
            first = groups[0]
            if isinstance(first, dict):
                first = dict(first)
                if "id" not in first and "group_id" in first:
                    first["id"] = first["group_id"]
                return first
    elif isinstance(res, list) and res and isinstance(res[0], dict):
        first = dict(res[0])
        if "id" not in first and "group_id" in first:
            first["id"] = first["group_id"]
        return first
    raise VkApiError("community not found")


def _upload_photo_file(
    upload_url: str, data: bytes, filename: str, *, timeout: int
) -> dict[str, Any]:
    """POST image bytes to a VK upload server; returns {server, photo, hash}."""
    try:
        resp = SESSION.post(
            upload_url,
            files={"photo": (filename, data)},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise VkApiError(f"upload network error ({type(exc).__name__})") from exc
    try:
        payload = resp.json()
    except Exception as exc:
        raise VkApiError(
            f"upload invalid json status={resp.status_code}",
            status_code=resp.status_code,
        ) from exc
    if resp.status_code >= 400 or not isinstance(payload, dict):
        raise VkApiError(f"upload http {resp.status_code}", status_code=resp.status_code)
    return payload


def upload_wall_photo(
    token: str,
    group_id: int,
    data: bytes,
    *,
    filename: str = "photo.jpg",
    timeout: int = 30,
) -> str:
    """Upload image bytes to the community wall album.

    Returns the ``photo{owner_id}_{id}`` attachment token for ``wall.post``.
    """
    gid = int(group_id or 0)
    if gid <= 0:
        raise VkApiError("community id is missing")
    if not data:
        raise VkApiError("empty image")
    server = _call(
        "photos.getWallUploadServer", token, {"group_id": gid}, timeout=timeout
    )
    upload_url = str((server or {}).get("upload_url") or "")
    if not upload_url:
        raise VkApiError("no wall upload url")
    up = _upload_photo_file(upload_url, data, filename, timeout=timeout)
    saved = _call(
        "photos.saveWallPhoto",
        token,
        {
            "group_id": gid,
            "server": up.get("server"),
            "photo": up.get("photo"),
            "hash": up.get("hash"),
        },
        timeout=timeout,
    )
    items = saved if isinstance(saved, list) else [saved]
    if isinstance(saved, dict):
        inner = saved.get("photo") or saved.get("items")
        if isinstance(inner, list):
            items = inner
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            owner_id = int(item.get("owner_id"))
            photo_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        return f"photo{owner_id}_{photo_id}"
    raise VkApiError("wall photo save returned no photo")


def post_wall(
    token: str,
    group_id: int,
    text: str,
    *,
    attachments: str = "",
    timeout: int = 15,
) -> int:
    """Publish a post on the community wall. Returns the wall post id."""
    gid = int(group_id or 0)
    if gid <= 0:
        raise VkApiError("community id is missing")
    body = (text or "").strip()
    if not body:
        raise VkApiError("empty message")
    if len(body) > MAX_POST_CHARS:
        body = body[: MAX_POST_CHARS - 1] + "…"
    params: dict[str, Any] = {
        "owner_id": -abs(gid),
        "from_group": 1,
        "message": body,
    }
    attach = (attachments or "").strip()
    if attach:
        params["attachments"] = attach
    res = _call("wall.post", token, params, timeout=timeout)
    post_id = 0
    if isinstance(res, dict):
        try:
            post_id = int(res.get("post_id") or 0)
        except (TypeError, ValueError):
            post_id = 0
    return post_id
