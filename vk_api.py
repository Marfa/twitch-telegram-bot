"""VK (VKontakte) Messages API — outbound-only alert delivery.

Uses a community access token (``VK_BOT_TOKEN``) with the «Сообщения
сообщества» permission. Sends messages via ``messages.send`` to a peer
(user id or chat id). Never log the token.
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import Any

import requests

from config import VK_API_VERSION, VK_BOT_TOKEN

logger = logging.getLogger(__name__)

API_BASE = "https://api.vk.com/method"
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "twitch-telegram-bot/vk"})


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


def configured() -> bool:
    return bool((VK_BOT_TOKEN or "").strip())


def normalize_peer_id(raw: object) -> int | None:
    """Positive numeric VK peer id (user id or chat id), or None."""
    text = str(raw or "").strip()
    if not text or not text.isdigit():
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    # VK user ids are positive; chats start at 2_000_000_001.
    if value <= 0 or value > 2_147_483_647:
        return None
    return value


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


def send_message(
    peer_id: int,
    text: str,
    *,
    token: str | None = None,
    session: requests.Session | None = None,
    timeout: int = 15,
) -> Any:
    """Send one message via messages.send. Raises VkApiError on failure."""
    auth = (token or VK_BOT_TOKEN or "").strip()
    if not auth:
        raise VkApiError("VK_BOT_TOKEN is not set", code=5)
    body = (text or "").strip()
    if not body:
        raise VkApiError("empty message")
    if len(body) > 4000:
        body = body[:3997] + "…"
    http = session or _SESSION
    try:
        resp = http.post(
            f"{API_BASE}/messages.send",
            data={
                "access_token": auth,
                "v": VK_API_VERSION,
                "peer_id": int(peer_id),
                "message": body,
                "random_id": secrets.randbelow(2**31 - 1) + 1,
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise VkApiError(f"network error ({type(exc).__name__})") from exc
    return _parse_response(resp)
