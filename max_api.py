"""MAX Messenger Bot API client (subscriptions webhook).

Docs: https://dev.max.ru/docs-api/methods/POST/subscriptions/
Base: https://platform-api2.max.ru

TLS: platform-api2.max.ru uses Russian Trusted CA (Mintsifry). Standard
certifi alone fails; we append ``certs/russian_trusted_root_ca.pem``.
(That same untrusted-outside-RU chain is why a Cloudflare Worker cannot
relay this API: Workers cannot trust a custom CA.)

Network isolation (MAX sees as little of this server as possible):

* Every request to MAX — API calls *and* the ``/uploads`` target MAX
  returns — goes through :func:`_request` and **only** via an egress
  proxy. MAX then sees the proxy's IP, not the VPS origin IP.
* Proxy source: a static ``MAX_PROXY_URL`` wins. With
  ``MAX_PROXY_AUTOPICK=1`` and no static URL, free public proxies are
  auto-picked (public lists → probe against MAX itself → fastest live
  one is cached; a dead pick is dropped and re-picked). Free proxies are
  untrusted and short-lived by nature: TLS keeps the token and alert
  content hidden from them, but each operator sees this server connect
  and MAX sees a rotating egress IP — accepted trade-off, opt-in only.
* No proxy available (none configured, or autopick finds no live one) =
  **no MAX traffic at all** (fail closed). No direct-connection fallback.
* Health probes (``get_me(reproxy=False)`` / ``has_egress_ready``) never
  run the free-proxy scan — same deferral as startup; only a cached or
  static proxy is checked.
* The MAX session ignores ambient ``HTTP_PROXY``/``HTTPS_PROXY``
  (``trust_env=False``), blocks cookies, refuses redirects, and sends a
  generic User-Agent — nothing about Python/requests, this repo, or the
  host.
* Image *downloads* (Twitch/IGDB CDNs, not MAX) use a separate direct
  session without the MAX proxy; only the upload to MAX is proxied.

Never log the access token, the webhook secret, or the proxy URL
(it may contain credentials).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookiePolicy
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunsplit

import certifi
import requests

logger = logging.getLogger(__name__)

API_BASE = "https://platform-api2.max.ru"
_SECRET_RE = re.compile(r"^[a-zA-Z0-9_-]{5,256}$")
_RU_ROOT = Path(__file__).resolve().parent / "certs" / "russian_trusted_root_ca.pem"
_verify_path: str | None = None
_default_session: requests.Session | None = None
_download_session: requests.Session | None = None
# Deliberately generic: no Python/requests/repo/host fingerprint for MAX.
_USER_AGENT = "Mozilla/5.0 (compatible; MessengerBot/1.0)"
# socks5 (local DNS) is refused on purpose: platform-api2.max.ru must be
# resolved at the proxy (socks5h / CONNECT), not by this server's resolver.
_PROXY_SCHEMES = ("http", "https", "socks5h")


class _NoCookiePolicy(CookiePolicy):
    """Refuse every cookie so MAX cannot tag/track this client via Set-Cookie."""

    netscape = True
    rfc2965 = False
    hide_cookie2 = False

    def set_ok(self, cookie, request):  # noqa: ANN001, ANN202
        return False

    def return_ok(self, cookie, request):  # noqa: ANN001, ANN202
        return False

    def domain_return_ok(self, domain, request):  # noqa: ANN001, ANN202
        return False

    def path_return_ok(self, path, request):  # noqa: ANN001, ANN202
        return False


class MaxApiError(Exception):
    """MAX API call failed."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _tls_verify() -> str | bool:
    """certifi + Russian Trusted Root (Max / Mintsifry)."""
    global _verify_path
    if _verify_path and Path(_verify_path).is_file():
        return _verify_path
    if not _RU_ROOT.is_file():
        logger.warning("Missing %s — Max TLS may fail", _RU_ROOT.name)
        return True
    combined = Path(certifi.where()).read_text(encoding="utf-8")
    combined += "\n" + _RU_ROOT.read_text(encoding="utf-8")
    fd, path = tempfile.mkstemp(prefix="max_ca_", suffix=".pem")
    os.close(fd)
    Path(path).write_text(combined, encoding="utf-8")
    _verify_path = path
    return path


def _proxy_url() -> str:
    return (os.getenv("MAX_PROXY_URL") or "").strip()


def _validated_proxy() -> str:
    """Dedicated MAX egress proxy URL, or raise (never fall back to direct).

    The raw value is never included in errors/logs: it may carry credentials.
    Prefer ``socks5h://`` / ``https://`` so target DNS resolves at the proxy.
    """
    raw = _proxy_url()
    if not raw:
        raise MaxApiError(
            "MAX_PROXY_URL not configured — MAX egress disabled",
            code="egress_not_configured",
        )
    try:
        parts = urlparse(raw)
        port = parts.port
    except ValueError as exc:
        raise MaxApiError("MAX_PROXY_URL invalid", code="proxy_config") from exc
    if (
        parts.scheme.lower() not in _PROXY_SCHEMES
        or not parts.hostname
        or parts.fragment
        or (port is not None and not (1 <= port <= 65535))
    ):
        raise MaxApiError("MAX_PROXY_URL invalid", code="proxy_config")
    return raw


def _autopick_enabled() -> bool:
    return (os.getenv("MAX_PROXY_AUTOPICK") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def egress_configured() -> bool:
    """True only when MAX traffic may leave — via a proxy, never direct."""
    try:
        _validated_proxy()
        return True
    except MaxApiError:
        return _autopick_enabled()


def has_egress_ready() -> bool:
    """True when MAX can be reached without running a free-proxy scan.

    Static ``MAX_PROXY_URL`` is ready when valid. Autopick is ready only
    while a previously confirmed proxy is still cached — cheap checks
    (health probes) must not call :func:`_picked_proxy`.
    """
    if _proxy_url():
        try:
            _validated_proxy()
            return True
        except MaxApiError:
            return False
    if not _autopick_enabled():
        return False
    with _autopick_lock:
        cached = _autopick_cache
    if not cached:
        return False
    return (time.monotonic() - cached[1]) < _AUTOPICK_TTL_SEC


def _current_proxy() -> str:
    """Static ``MAX_PROXY_URL`` if set, else an auto-picked free proxy."""
    if _proxy_url():
        return _validated_proxy()
    if _autopick_enabled():
        return _picked_proxy()
    return _validated_proxy()  # raises egress_not_configured


def _proxies() -> dict[str, str]:
    proxy = _current_proxy()
    return {"http": proxy, "https": proxy}


# --- Free-proxy autopick (opt-in: MAX_PROXY_AUTOPICK=1, no static proxy) ---

_AUTOPICK_TTL_SEC = 600.0
_AUTOPICK_PROBE_TIMEOUT = 6.0
_AUTOPICK_MAX_CANDIDATES = 96
_AUTOPICK_BATCH = 24
_HOSTPORT_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})$")
_AUTOPICK_SOCKS_LISTS = (
    "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/socks5.txt",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=ipport&format=text&protocol=socks5",
)
_AUTOPICK_GEONODE_SOCKS = (
    "https://proxylist.geonode.com/api/proxy-list?limit=100&page=1"
    "&sort_by=lastChecked&sort_type=desc&protocols=socks5"
)
_AUTOPICK_HTTPS_LIST = (
    "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/https.txt"
)
_autopick_lock = threading.Lock()
_autopick_cache: tuple[str, float] | None = None


def _proxy_from_hostport(host: str, port_raw: str, scheme: str) -> str | None:
    """``scheme://ip:port`` for a public IP literal only, else None."""
    try:
        ip = ipaddress.ip_address((host or "").strip())
        port = int(port_raw)
    except ValueError:
        return None
    if not ip.is_global or not (1 <= port <= 65535):
        return None
    return f"{scheme}://{ip}:{port}"


def _parse_proxy_list(text: str, scheme: str) -> list[str]:
    out: list[str] = []
    for line in (text or "").splitlines():
        m = _HOSTPORT_RE.match(line.strip().removeprefix("socks5://"))
        if m:
            url = _proxy_from_hostport(m.group(1), m.group(2), scheme)
            if url:
                out.append(url)
    return out


def _socks_supported() -> bool:
    try:
        import socks  # noqa: F401  (PySocks, present via streamlink)
    except ImportError:
        return False
    return True


def _fetch_text(url: str) -> str:
    """Fetch a proxy list directly (these services may see the VPS IP)."""
    session = requests.Session()
    session.trust_env = False
    try:
        resp = session.get(
            url, headers={"User-Agent": _USER_AGENT}, timeout=12
        )
        if resp.status_code != 200:
            return ""
        return resp.text or ""
    except requests.RequestException:
        return ""
    finally:
        session.close()


def _fetch_candidates() -> list[str]:
    """Deduped candidate proxy URLs from the public free lists."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(url: str | None) -> None:
        if url and url not in seen:
            seen.add(url)
            out.append(url)

    if _socks_supported():
        # Geonode first: sorted by lastChecked, the freshest of the lists.
        try:
            data = json.loads(_fetch_text(_AUTOPICK_GEONODE_SOCKS) or "{}")
            rows = data.get("data") if isinstance(data, dict) else None
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict):
                    _add(
                        _proxy_from_hostport(
                            str(row.get("ip") or ""),
                            str(row.get("port") or ""),
                            "socks5h",
                        )
                    )
        except (ValueError, TypeError):
            pass
        for source in _AUTOPICK_SOCKS_LISTS:
            for url in _parse_proxy_list(_fetch_text(source), "socks5h"):
                _add(url)
    if len(out) < 24:
        # HTTP(S) CONNECT proxies as a supplement (usually worse, still MAX-
        # reachable); they join the same MAX probe as SOCKS candidates.
        for url in _parse_proxy_list(_fetch_text(_AUTOPICK_HTTPS_LIST), "http"):
            _add(url)
    return out[:_AUTOPICK_MAX_CANDIDATES]


def _probe_candidate(proxy_url: str) -> tuple[str, float | None]:
    """(proxy, latency) when MAX answers 401/403 through it, else (proxy, None).

    The probe carries a dummy Authorization value — no bot credential is
    ever sent to a candidate — but the candidate operator does see this
    server connect, and MAX sees an unauthenticated hit from its IP.
    """
    session = requests.Session()
    session.trust_env = False
    started = time.monotonic()
    try:
        resp = session.get(
            f"{API_BASE}/me",
            headers={
                "Authorization": "autopick-probe",
                "User-Agent": _USER_AGENT,
            },
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=_AUTOPICK_PROBE_TIMEOUT,
            verify=_tls_verify(),
            allow_redirects=False,
        )
    except Exception:
        return proxy_url, None
    finally:
        session.close()
    if resp.status_code in (401, 403):
        return proxy_url, time.monotonic() - started
    return proxy_url, None


def _picked_proxy() -> str:
    """Fastest live free proxy (cached); raises when none is reachable."""
    global _autopick_cache
    with _autopick_lock:
        now = time.monotonic()
        if _autopick_cache and (now - _autopick_cache[1]) < _AUTOPICK_TTL_SEC:
            return _autopick_cache[0]
        candidates = _fetch_candidates()
        best: str | None = None
        best_latency = float("inf")
        # Batch by batch: take the fastest live one from the first batch
        # that has any — no need to probe the whole list every time.
        # Free proxies die between probe and use, so the winner must pass
        # a second confirmation probe before it is cached.
        for start in range(0, len(candidates), _AUTOPICK_BATCH):
            batch = candidates[start : start + _AUTOPICK_BATCH]
            with ThreadPoolExecutor(max_workers=16) as pool:
                alive = [
                    (latency, url)
                    for url, latency in pool.map(_probe_candidate, batch)
                    if latency is not None
                ]
            for latency, url in sorted(alive, key=lambda item: item[0]):
                _url, confirm = _probe_candidate(url)
                if confirm is not None:
                    best, best_latency = url, latency
                    break
            if best is not None:
                break
        if best is None:
            _autopick_cache = None
            raise MaxApiError(
                "autopick found no live proxy for MAX",
                code="autopick_empty",
            )
        _autopick_cache = (best, time.monotonic())
        # Never log the proxy address; latency/counts are enough to debug.
        logger.info(
            "MAX autopick: egress selected (probe %.1fs, %d candidates)",
            best_latency,
            len(candidates),
        )
        return best


def _invalidate_autopick(proxy_url: str) -> None:
    """Drop ``proxy_url`` from the autopick cache if it is the cached one."""
    global _autopick_cache
    with _autopick_lock:
        if _autopick_cache and _autopick_cache[0] == proxy_url:
            _autopick_cache = None


def _reset_autopick_for_tests() -> None:
    global _autopick_cache
    with _autopick_lock:
        _autopick_cache = None


def _harden(
    session: requests.Session, *, accept_json: bool = True
) -> requests.Session:
    session.trust_env = False
    try:
        headers = {"User-Agent": _USER_AGENT}
        if accept_json:
            headers["Accept"] = "application/json"
        session.headers.update(headers)
        session.cookies.set_policy(_NoCookiePolicy())
        session.cookies.clear()
    except Exception:
        pass
    return session


def _http(session: requests.Session | None = None) -> requests.Session:
    global _default_session
    if session is not None:
        return session
    if _default_session is None:
        _default_session = _harden(requests.Session())
    return _default_session


def _image_http(session: requests.Session | None = None) -> requests.Session:
    """Direct (unproxied) session for Twitch/IGDB image downloads only."""
    global _download_session
    if session is not None:
        return session
    if _download_session is None:
        _download_session = _harden(requests.Session(), accept_json=False)
    return _download_session


def _request(
    method: str,
    url: str,
    *,
    session: requests.Session | None = None,
    reproxy: bool = True,
    **kwargs: Any,
) -> requests.Response:
    """Single egress point for *all* MAX traffic: proxied, no redirects.

    Raises MaxApiError before any socket is opened when the dedicated
    proxy is missing/invalid — MAX never sees a direct VPS connection.

    ``reproxy=False`` (health probes): one attempt via the current proxy
    only — never scan free lists or rotate picks from a monitor poll.
    """
    http = _http(session)
    kwargs.setdefault("timeout", 30)
    kwargs.setdefault("verify", _tls_verify())
    kwargs["allow_redirects"] = False
    # Retry policy. GETs are idempotent: re-pick + retry when a proxy
    # died. Writes are retried only on ProxyError (the request never left
    # the proxy, so MAX cannot have processed it) and only in autopick
    # mode; otherwise a dead pick is dropped so the *next* call re-picks.
    autopick_active = not _proxy_url() and _autopick_enabled()
    is_get = method.upper() == "GET"
    if not reproxy:
        attempts = 1
    else:
        attempts = 3 if autopick_active else (2 if is_get else 1)
    for attempt in range(attempts):
        if reproxy:
            proxy_url = _current_proxy()
        elif _proxy_url():
            proxy_url = _validated_proxy()
        else:
            # Cached autopick only — never call _picked_proxy from health.
            with _autopick_lock:
                cached = _autopick_cache
            if not cached or (time.monotonic() - cached[1]) >= _AUTOPICK_TTL_SEC:
                raise MaxApiError(
                    "autopick deferred — no cached proxy",
                    code="autopick_deferred",
                )
            proxy_url = cached[0]
        kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
        try:
            http.cookies.clear()
        except Exception:
            pass
        try:
            resp = http.request(method, url, **kwargs)
        except requests.RequestException as exc:
            _invalidate_autopick(proxy_url)
            retryable = reproxy and (
                is_get or isinstance(exc, requests.exceptions.ProxyError)
            )
            if retryable and attempt + 1 < attempts:
                continue
            # str(exc) can embed the proxy URL (credentials) — type only.
            raise MaxApiError(
                f"network error ({type(exc).__name__})",
                code="network",
            ) from exc
        try:
            http.cookies.clear()
        except Exception:
            pass
        if 300 <= resp.status_code < 400:
            raise MaxApiError(
                "redirect refused",
                status_code=resp.status_code,
                code="redirect",
            )
        return resp
    raise MaxApiError("network error (no attempt)", code="network")  # pragma: no cover


def _access_token() -> str:
    token = (os.getenv("MAX_BOT_TOKEN") or "").strip()
    if not token:
        raise MaxApiError("MAX_BOT_TOKEN is not set")
    return token


def _headers(token: str | None = None) -> dict[str, str]:
    return {
        "Authorization": token or _access_token(),
        "Content-Type": "application/json",
    }


def _parse_body(resp: requests.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except Exception as exc:
        raise MaxApiError(
            f"invalid json status={resp.status_code}",
            status_code=resp.status_code,
        ) from exc
    return data if isinstance(data, dict) else {}


def _raise_if_failed(resp: requests.Response, data: dict[str, Any]) -> None:
    if 300 <= resp.status_code < 400:
        raise MaxApiError(
            "redirect refused", status_code=resp.status_code, code="redirect"
        )
    if resp.status_code == 401:
        raise MaxApiError("unauthorized", status_code=401, code="unauthorized")
    # POST/DELETE /subscriptions: HTTP 200 with success:false in body.
    if resp.status_code == 200 and data.get("success") is False:
        raise MaxApiError(
            str(data.get("message") or "request failed"),
            status_code=200,
            code=str(data.get("code") or "") or None,
        )
    if resp.status_code >= 400:
        raise MaxApiError(
            str(data.get("message") or f"http {resp.status_code}"),
            status_code=resp.status_code,
            code=str(data.get("code") or "") or None,
        )


def get_me(
    *,
    token: str | None = None,
    session: requests.Session | None = None,
    reproxy: bool = True,
) -> dict[str, Any]:
    """GET /me — bot identity.

    ``reproxy=False`` for health probes: one shot via the current/cached
    proxy, no free-list scan or pick rotation.
    """
    resp = _request(
        "GET",
        f"{API_BASE}/me",
        headers=_headers(token),
        session=session,
        reproxy=reproxy,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def set_my_commands(
    commands: list[dict[str, str]],
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """PATCH /me/commands — replace slash-command hints (max 32).

    Empty ``commands`` clears the list. Each item needs ``name`` (1–64) and
    optional ``description`` (1–128). Shown when the user types ``/`` in a
    dialog (iOS/Android/desktop) or group (iOS/Android); not in channels.
    """
    body: dict[str, Any] = {
        "commands": [
            {
                "name": str(c.get("name") or "").strip()[:64],
                **(
                    {"description": str(c["description"]).strip()[:128]}
                    if (c.get("description") or "").strip()
                    else {}
                ),
            }
            for c in commands
            if str(c.get("name") or "").strip()
        ]
    }
    resp = _request(
        "PATCH",
        f"{API_BASE}/me/commands",
        headers=_headers(token),
        json=body,
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def is_image_upload_error(exc: BaseException) -> bool:
    """True when Max rejected an image attachment (do not pause destination)."""
    if not isinstance(exc, MaxApiError):
        return False
    msg = str(exc).lower()
    code = str(exc.code or "").lower()
    return any(
        token in msg or token in code
        for token in (
            "failed to upload image",
            "upload image",
            "attachment.not.ready",
            "process.attachment",
            "errors.process.attachment",
        )
    )


def _extract_upload_token(data: dict[str, Any]) -> str | None:
    """Pull media token from POST /uploads or multipart upload responses."""
    direct = str(data.get("token") or "").strip()
    if direct:
        return direct
    photos = data.get("photos")
    if isinstance(photos, dict):
        for entry in photos.values():
            if isinstance(entry, dict):
                tok = str(entry.get("token") or "").strip()
                if tok:
                    return tok
            elif isinstance(entry, str) and entry.strip():
                return entry.strip()
    return None


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to delete temp Max image %s: %s", path, exc)


# Only image CDNs the bot itself produces may be fetched. A user-editable URL
# must never reach internal services (CodeQL py/full-ssrf).
_IMAGE_HOSTS = (
    "static-cdn.jtvnw.net",
    "clips-media-assets2.twitch.tv",
    "images.igdb.com",
)


def _trusted_image_url(raw: str) -> str | None:
    """Canonical https image URL on a known CDN, or None when not allowed."""
    text = (raw or "").strip()
    if not text or len(text) > 2048:
        return None
    try:
        parts = urlparse(text)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or parts.username or parts.password:
        return None
    if parts.port not in (None, 443):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not any(
        host == allowed or host.endswith("." + allowed) for allowed in _IMAGE_HOSTS
    ):
        return None
    return urlunsplit(("https", host, parts.path or "/", parts.query, ""))


def _download_image_to_temp(url: str, *, session: requests.Session | None = None) -> Path:
    """Download image to a temp file. Caller must delete the path (use finally)."""
    href = _trusted_image_url(url)
    if href is None:
        raise MaxApiError("image url not allowed", code="proto.payload")
    http = _image_http(session)
    try:
        resp = http.get(
            href,
            timeout=30,
            verify=True,
            stream=True,
            allow_redirects=False,
            # Not MAX traffic: never send the image CDN via the MAX proxy.
            proxies={"http": None, "https": None},
        )
    except requests.RequestException as exc:
        raise MaxApiError(f"network error ({type(exc).__name__})") from exc
    path: Path | None = None
    try:
        if resp.is_redirect:
            raise MaxApiError(
                f"image download redirect http {resp.status_code}",
                status_code=resp.status_code,
            )
        if resp.status_code >= 400:
            raise MaxApiError(
                f"image download http {resp.status_code}",
                status_code=resp.status_code,
            )
        ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
        if not ctype.startswith("image/"):
            ctype = "image/jpeg"
        ext = {
            "image/png": "png",
            "image/gif": "gif",
            "image/webp": "webp",
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
        }.get(ctype.lower(), "jpg")
        fd, name = tempfile.mkstemp(prefix="max_alert_img_", suffix=f".{ext}")
        path = Path(name)
        with os.fdopen(fd, "wb") as out:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if chunk:
                    out.write(chunk)
        if path.stat().st_size <= 0:
            raise MaxApiError("empty image download")
        return path
    except Exception:
        _unlink_quiet(path)
        raise
    finally:
        resp.close()


def _validated_upload_url(raw: str) -> str:
    """Upload target MAX returned — trust only ``*.max.ru`` over https:443.

    The multipart POST carries our Authorization header; following an
    arbitrary URL would let a compromised/malicious MAX response make this
    server POST the bot token (and a file) to any host, including internal
    ones. An unexpected host fails here and the caller falls back to a
    plain URL attachment (MAX fetches the Twitch image itself).
    """
    text = (raw or "").strip()
    try:
        parts = urlparse(text)
        _ = parts.port
    except ValueError as exc:
        raise MaxApiError("uploads: bad url", code="upload_url") from exc
    host = (parts.hostname or "").lower().rstrip(".")
    if (
        parts.scheme.lower() != "https"
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or not (host == "max.ru" or host.endswith(".max.ru"))
    ):
        raise MaxApiError("uploads: untrusted url host", code="upload_url")
    return text


def upload_image_file(
    path: Path | str,
    *,
    content_type: str = "image/jpeg",
    token: str | None = None,
    session: requests.Session | None = None,
) -> str:
    """POST /uploads + multipart from a local file; return Max attachment token."""
    file_path = Path(path)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise MaxApiError("empty image", code="proto.payload")
    auth = token or _access_token()
    resp = _request(
        "POST",
        f"{API_BASE}/uploads",
        headers={"Authorization": auth},
        params={"type": "image"},
        session=session,
    )
    meta = _parse_body(resp)
    _raise_if_failed(resp, meta)
    early = _extract_upload_token(meta)
    upload_url = str(meta.get("url") or "").strip()
    if early and not upload_url:
        return early
    if not upload_url:
        raise MaxApiError(
            "uploads: missing url",
            status_code=resp.status_code,
            code=str(meta.get("code") or "") or None,
        )
    name = file_path.name[:200] or "image.jpg"
    ctype = content_type or "image/jpeg"
    upload_url = _validated_upload_url(upload_url)
    with file_path.open("rb") as fh:
        up = _request(
            "POST",
            upload_url,
            headers={"Authorization": auth},
            files={"data": (name, fh, ctype)},
            timeout=60,
            session=session,
        )
    body = _parse_body(up)
    _raise_if_failed(up, body)
    out = _extract_upload_token(body) or early
    if not out:
        raise MaxApiError(
            "uploads: missing token",
            status_code=up.status_code,
            code=str(body.get("code") or "") or None,
        )
    return out


def upload_image_from_url(
    url: str,
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> str:
    """Download ``url`` to a temp file, upload to Max, always delete the temp file.

    Temp file is removed on success and on any error after download started.
    """
    href = (url or "").strip()
    path: Path | None = None
    try:
        path = _download_image_to_temp(href, session=session)
        suffix = path.suffix.lower().lstrip(".")
        ctype = {
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
        }.get(suffix, "image/jpeg")
        return upload_image_file(
            path, content_type=ctype, token=token, session=session
        )
    finally:
        _unlink_quiet(path)


def send_message(
    *,
    text: str,
    user_id: int | None = None,
    chat_id: int | None = None,
    attachments: list[dict[str, Any]] | None = None,
    disable_link_preview: bool | None = None,
    text_format: str | None = None,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """POST /messages — send to a user (DM) or chat/channel."""
    if user_id is None and chat_id is None:
        raise MaxApiError("user_id or chat_id required", code="proto.payload")
    if user_id is not None and chat_id is not None:
        raise MaxApiError(
            "pass only one of user_id or chat_id",
            code="proto.payload",
        )
    params: dict[str, Any] = {}
    if user_id is not None:
        params["user_id"] = int(user_id)
    if chat_id is not None:
        params["chat_id"] = int(chat_id)
    if disable_link_preview is not None:
        params["disable_link_preview"] = bool(disable_link_preview)

    body: dict[str, Any] = {"text": text if text is not None else ""}
    fmt = (text_format or "").strip().lower()
    if fmt:
        if fmt not in ("html", "markdown"):
            raise MaxApiError(
                "text_format must be html or markdown",
                code="proto.payload",
            )
        body["format"] = fmt
    if attachments is not None:
        body["attachments"] = list(attachments)

    resp = _request(
        "POST",
        f"{API_BASE}/messages",
        headers=_headers(token),
        params=params,
        json=body,
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def answer_callback(
    callback_id: str,
    *,
    message: dict[str, Any] | None = None,
    notification: str | None = None,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """POST /answers — react to ``message_callback`` (edit message and/or toast)."""
    cid = (callback_id or "").strip()
    if not cid:
        raise MaxApiError("callback_id required", code="proto.payload")
    body: dict[str, Any] = {}
    if message is not None:
        body["message"] = message
    if notification is not None:
        body["notification"] = notification
    if not body:
        raise MaxApiError(
            "message or notification required",
            code="proto.payload",
        )
    resp = _request(
        "POST",
        f"{API_BASE}/answers",
        headers=_headers(token),
        params={"callback_id": cid},
        json=body,
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def subscribe(
    url: str,
    *,
    update_types: list[str] | None = None,
    secret: str | None = None,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """POST /subscriptions — deliver bot updates to ``url`` via webhook.

    ``secret`` (optional) must match ``^[a-zA-Z0-9_-]{5,256}$``; MAX sends it
    as ``X-Max-Bot-Api-Secret`` on each webhook request.
    """
    endpoint = (url or "").strip()
    if not endpoint.startswith("https://"):
        raise MaxApiError("url must be https:// on port 443")
    body: dict[str, Any] = {"url": endpoint}
    if update_types:
        body["update_types"] = list(update_types)
    if secret is not None:
        sec = str(secret).strip()
        if not _SECRET_RE.fullmatch(sec):
            raise MaxApiError(
                "secret must match ^[a-zA-Z0-9_-]{5,256}$",
                code="proto.payload",
            )
        body["secret"] = sec

    resp = _request(
        "POST",
        f"{API_BASE}/subscriptions",
        headers=_headers(token),
        json=body,
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def list_subscriptions(
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """GET /subscriptions — current webhook subscriptions."""
    resp = _request(
        "GET", f"{API_BASE}/subscriptions", headers=_headers(token), session=session
    )
    data = _parse_body(resp)
    if resp.status_code == 401:
        raise MaxApiError("unauthorized", status_code=401, code="unauthorized")
    if resp.status_code >= 400:
        raise MaxApiError(
            str(data.get("message") or f"http {resp.status_code}"),
            status_code=resp.status_code,
            code=str(data.get("code") or "") or None,
        )
    subs = data.get("subscriptions")
    if isinstance(subs, list):
        return [s for s in subs if isinstance(s, dict)]
    return []


def unsubscribe(
    url: str,
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """DELETE /subscriptions?url=… — drop webhook subscription."""
    endpoint = (url or "").strip()
    if not endpoint.startswith("https://"):
        raise MaxApiError("url must be https://")
    resp = _request(
        "DELETE",
        f"{API_BASE}/subscriptions",
        headers=_headers(token),
        params={"url": endpoint},
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def get_chat(
    chat_ref: int | str,
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """GET /chats/{chatId|chatLink} — chat/channel by id or public slug.

    Numeric id → ``/chats/{id}``. Public channel link/slug (``channel_twitchbot``,
    ``@channel_twitchbot``, or ``https://max.ru/channel_twitchbot``) →
    ``/chats/{slug}`` (channels only).
    """
    path_id = _chat_path_segment(chat_ref)
    resp = _request(
        "GET",
        f"{API_BASE}/chats/{path_id}",
        headers=_headers(token),
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def _chat_path_segment(chat_ref: int | str) -> str:
    if isinstance(chat_ref, int):
        return str(int(chat_ref))
    raw = str(chat_ref or "").strip()
    if not raw:
        raise MaxApiError("chat_ref required", code="proto.payload")
    if re.fullmatch(r"-?\d+", raw):
        return str(int(raw))
    # https://max.ru/channel_twitchbot → channel_twitchbot
    if "://" in raw or raw.startswith("max.ru/"):
        raw = raw.rstrip("/").rsplit("/", 1)[-1]
    return raw.lstrip("@")


def get_chat_membership(
    chat_id: int,
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """GET /chats/{chatId}/members/me — bot membership + admin permissions."""
    cid = int(chat_id)
    resp = _request(
        "GET",
        f"{API_BASE}/chats/{cid}/members/me",
        headers=_headers(token),
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def bot_can_post(membership: dict[str, Any] | None, *, is_channel: bool) -> bool:
    """Whether the bot may send messages into this chat/channel."""
    if not isinstance(membership, dict):
        return False
    if not is_channel:
        # Group: membership is enough to POST /messages for a normal participant.
        return True
    if membership.get("is_owner") or membership.get("is_admin"):
        perms = membership.get("permissions")
        if not isinstance(perms, list) or not perms:
            # Owner/admin with no permissions list — allow write.
            return True
        names = {str(p).strip() for p in perms if p is not None}
        return bool(
            names
            & {
                "write",
                "post_edit_delete_message",
                "edit",
                "edit_message",
            }
        )
    return False


def message_mid(payload: dict[str, Any] | None) -> str:
    """Extract ``Message.body.mid`` from a send/get payload (empty if missing)."""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if not isinstance(message, dict):
        message = payload
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    mid = body.get("mid") or message.get("mid") or payload.get("mid")
    return str(mid or "").strip()


def pin_message(
    chat_id: int,
    message_id: str,
    *,
    notify: bool = False,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """PUT /chats/{chatId}/pin — pin a post (Max multipin keeps prior pins)."""
    mid = (message_id or "").strip()
    if not mid:
        raise MaxApiError("message_id required", code="proto.payload")
    resp = _request(
        "PUT",
        f"{API_BASE}/chats/{int(chat_id)}/pin",
        headers=_headers(token),
        json={"message_id": mid, "notify": bool(notify)},
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data


def unpin_message(
    chat_id: int,
    *,
    token: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """DELETE /chats/{chatId}/pin — unpin (API has no per-mid select yet)."""
    resp = _request(
        "DELETE",
        f"{API_BASE}/chats/{int(chat_id)}/pin",
        headers=_headers(token),
        session=session,
    )
    data = _parse_body(resp)
    _raise_if_failed(resp, data)
    return data
