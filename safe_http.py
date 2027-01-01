"""SSRF-safe outbound GET for attacker-influenced URLs (stream thumbnails, etc.).

Reuses the blocked-address policy from outbound_webhook: every redirect hop is
re-validated, private/loopback/link-local destinations are rejected after DNS
resolution, and the body is size-capped. DNS-rebinding between check and connect
is not pinned here — callers fetch public CDN media, not user-configured hooks.
"""
from __future__ import annotations

import logging
from urllib.parse import urljoin, urlparse

import requests

from outbound_webhook import _is_blocked_host

logger = logging.getLogger(__name__)

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_HOPS = 3
_DEFAULT_MAX_BYTES = 20 * 1024 * 1024


class SafeFetchError(Exception):
    """URL rejected by policy or too many redirects."""


def _validated_url(url: str) -> str:
    text = str(url or "").strip()
    try:
        parts = urlparse(text)
    except Exception as exc:
        raise SafeFetchError("invalid url") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SafeFetchError("invalid url")
    if parts.username or parts.password:
        raise SafeFetchError("invalid url")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise SafeFetchError("blocked host")
    if _is_blocked_host(host):
        raise SafeFetchError("blocked host")
    return text


def safe_public_get(
    url: str,
    *,
    timeout: float,
    max_bytes: int | None = _DEFAULT_MAX_BYTES,
    session: requests.Session | None = None,
    headers: dict | None = None,
) -> requests.Response:
    """GET ``url`` after SSRF checks; redirects are followed manually, each hop re-validated.

    Raises SafeFetchError for rejected URLs/redirects, requests.RequestException
    for transport failures, and ValueError when the body exceeds ``max_bytes``.
    """
    current = _validated_url(url)
    client = session or requests
    for _ in range(_MAX_HOPS + 1):
        resp = client.get(
            current,
            timeout=timeout,
            allow_redirects=False,
            headers=headers,
        )
        if resp.status_code in _REDIRECT_STATUSES:
            location = resp.headers.get("location") or ""
            if not location:
                return resp
            current = _validated_url(urljoin(current, location))
            continue
        if max_bytes is not None:
            declared = resp.headers.get("content-length")
            if declared is not None:
                try:
                    declared_len = int(declared)
                except ValueError:
                    declared_len = None
                if declared_len is not None and declared_len > max_bytes:
                    raise ValueError("response too large")
        return resp
    raise SafeFetchError("too many redirects")


def safe_public_get_bytes(
    url: str,
    *,
    timeout: float,
    max_bytes: int | None = _DEFAULT_MAX_BYTES,
    session: requests.Session | None = None,
) -> bytes:
    """safe_public_get + bounded body read. Raises for HTTP errors; empty body gives b''."""
    resp = safe_public_get(url, timeout=timeout, max_bytes=max_bytes, session=session)
    resp.raise_for_status()
    if max_bytes is None:
        return resp.content
    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("response too large")
        chunks.append(chunk)
    return b"".join(chunks)
