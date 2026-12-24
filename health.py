from __future__ import annotations

import asyncio
import fcntl
import html
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

_ready = False
_ready_at = 0.0
_ready_lock = threading.Lock()
_streams_ok_at = 0.0
_db_ping: Callable[[], bool] | None = None
_HEALTH_PROBES_LOCK = threading.Lock()

_PENDING_LOGIN_TTL_SEC = 600
# Thread lock + file store so create_pending_login_state from a one-shot script in the
# same container is visible to the bot process that handles the callback.
# State is uuid4 (not secrets.token_*), so the on-disk map is not a password store.
_pending_login_lock = threading.Lock()

# Inbound sliding-window limits for abuse-prone paths (/health excluded).
# Keyed by client IP (direct peer). Behind nginx, prefer limit_req there too.
_HTTP_RL_LOCK = threading.Lock()
_HTTP_RL_HITS: dict[str, list[float]] = {}
# Shed logging state: one line per bucket kind per window, so a flood cannot amplify logs.
_HTTP_RL_SHED_LAST: dict[str, float] = {}
_HTTP_RL_SHED_COUNT: dict[str, int] = {}
_HTTP_RL_OAUTH_LIMIT = 60
_HTTP_RL_OAUTH_WINDOW_SEC = 60.0
_HTTP_RL_HOOKS_LIMIT = 300
_HTTP_RL_HOOKS_WINDOW_SEC = 60.0
_HTTP_RL_MEDIA_LIMIT = 30
_HTTP_RL_MEDIA_WINDOW_SEC = 60.0
_HTTP_RL_VOD_LIMIT = 600
_HTTP_RL_VOD_WINDOW_SEC = 60.0
_HTTP_RL_MAX_KEYS = 10_000
_COMPILATION_TOKEN_RE = re.compile(r"^/media/compilations/([A-Za-z0-9_-]{20,64})\.mp4$")
_compilation_db: Any | None = None
_COMPILATION_DB_LOCK = threading.Lock()
_site_twitch: Any | None = None
_SITE_TWITCH_LOCK = threading.Lock()
_live_premium_cache: tuple[float, str | None] = (0.0, None)
_LIVE_PREMIUM_CACHE_TTL_SEC = 45.0
_LIVE_PREMIUM_LOCK = threading.Lock()


def _http_client_ip(handler: BaseHTTPRequestHandler) -> str:
    return handler.client_address[0] if handler.client_address else "unknown"


def _http_rate_limit_trim(hits: list[float], cutoff: float) -> None:
    """Drop the timestamps that left the window, oldest first."""
    drop = 0
    for ts in hits:
        if ts >= cutoff:
            break
        drop += 1
    if drop:
        del hits[:drop]


def _http_rate_limit_sweep(cutoff: float) -> None:
    """Forget idle buckets when the key count passes the cap."""
    if len(_HTTP_RL_HITS) <= _HTTP_RL_MAX_KEYS:
        return
    stale = [k for k, v in _HTTP_RL_HITS.items() if not v or v[-1] < cutoff]
    for k in stale[: _HTTP_RL_MAX_KEYS // 2]:
        _HTTP_RL_HITS.pop(k, None)


def _http_rate_limit_allow(
    bucket_key: str, *, limit: int, window_sec: float
) -> bool:
    """Record a hit; return False when over limit (request should be 429)."""
    now = time.monotonic()
    cutoff = now - window_sec
    with _HTTP_RL_LOCK:
        hits = _HTTP_RL_HITS.setdefault(bucket_key, [])
        _http_rate_limit_trim(hits, cutoff)
        if len(hits) >= limit:
            return False
        hits.append(now)
        _http_rate_limit_sweep(cutoff)
        return True


def _http_rate_limit_refund(bucket_key: str) -> None:
    """Give back the newest hit of a bucket, for a request that spent nothing.

    A caller records its hit before a later check refuses it, so a refusal must
    not use up the caller's own window.
    """
    with _HTTP_RL_LOCK:
        hits = _HTTP_RL_HITS.get(bucket_key)
        if hits:
            hits.pop()


def _http_rate_limits_admit(buckets: list[tuple[str, int, float]]) -> str | None:
    """Admit one request through several buckets as a whole.

    Returns None when every bucket admits it, with one recorded hit in each,
    otherwise the key of the first bucket that rejects it. A rejected request
    spends no quota in any bucket, so a window that sheds it cannot extend the
    lockout of the others.
    """
    now = time.monotonic()
    with _HTTP_RL_LOCK:
        for bucket_key, limit, window_sec in buckets:
            hits = _HTTP_RL_HITS.setdefault(bucket_key, [])
            _http_rate_limit_trim(hits, now - window_sec)
            if len(hits) >= limit:
                return bucket_key
        for bucket_key, _limit, _window_sec in buckets:
            _HTTP_RL_HITS[bucket_key].append(now)
        _http_rate_limit_sweep(now - max(window_sec for _, _, window_sec in buckets))
        return None


def reset_http_rate_limits_for_tests() -> None:
    with _HTTP_RL_LOCK:
        _HTTP_RL_HITS.clear()
        _HTTP_RL_SHED_LAST.clear()
        _HTTP_RL_SHED_COUNT.clear()


def _note_http_rate_limited(kind: str, path: str, window_sec: float) -> None:
    """Report shed requests once per kind per window, counting the ones not logged."""
    now = time.monotonic()
    with _HTTP_RL_LOCK:
        last = _HTTP_RL_SHED_LAST.get(kind)
        if last is not None and now - last < window_sec:
            _HTTP_RL_SHED_COUNT[kind] = _HTTP_RL_SHED_COUNT.get(kind, 0) + 1
            return
        _HTTP_RL_SHED_LAST[kind] = now
        unshed_since_last = _HTTP_RL_SHED_COUNT.pop(kind, 0)
    logger.warning(
        "http rate limit shed kind=%s path=%s not_logged_since_last=%s",
        kind,
        path,
        unshed_since_last,
    )


def _send_rate_limited(handler: BaseHTTPRequestHandler, *, retry_after: int) -> None:
    body = b"rate limit exceeded"
    handler.send_response(429)
    handler.send_header("Content-Type", "text/plain")
    handler.send_header("Retry-After", str(retry_after))
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _enforce_http_rate_limit(handler: BaseHTTPRequestHandler, path: str) -> bool:
    """If limited, send 429 and return True; otherwise return False."""
    if path.startswith("/oauth/"):
        limit, window = _HTTP_RL_OAUTH_LIMIT, _HTTP_RL_OAUTH_WINDOW_SEC
        kind = "oauth"
    elif path.startswith("/hooks/") or path == "/telegram/webhook":
        limit, window = _HTTP_RL_HOOKS_LIMIT, _HTTP_RL_HOOKS_WINDOW_SEC
        kind = "hooks"
    elif path.startswith("/media/"):
        limit, window = _HTTP_RL_MEDIA_LIMIT, _HTTP_RL_MEDIA_WINDOW_SEC
        kind = "media"
    elif path.startswith("/vod/"):
        limit, window = _HTTP_RL_VOD_LIMIT, _HTTP_RL_VOD_WINDOW_SEC
        kind = "vod"
    else:
        return False
    key = f"{kind}:{_http_client_ip(handler)}"
    if _http_rate_limit_allow(key, limit=limit, window_sec=window):
        return False
    _note_http_rate_limited(kind, path, window)
    _send_rate_limited(handler, retry_after=max(1, int(window)))
    return True


def _pending_login_store_path() -> Path:
    override = (os.getenv("OAUTH_PENDING_PATH") or "").strip()
    if override:
        return Path(override)
    data = Path("/data")
    if data.is_dir() and os.access(data, os.W_OK):
        return data / "oauth_pending.json"
    return Path(tempfile.gettempdir()) / "twitch_bot_oauth_pending.json"


@contextmanager
def _pending_login_file_lock() -> Iterator[None]:
    path = _pending_login_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _read_pending_login_store() -> dict[str, list[Any]]:
    path = _pending_login_store_path()
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        logger.exception("Failed to read pending login store %s", path)
        return {}
    if not text:
        return {}
    # Legacy ciphertext / hashed-key formats — discard (TTL ≤10 min).
    if text.startswith("enc:v") or not text.startswith("{"):
        return {}
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        logger.exception("Failed to parse pending login store %s", path)
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_pending_login_store(store: dict[str, list[Any]]) -> None:
    path = _pending_login_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(store), encoding="utf-8")
    tmp.replace(path)


def _purge_pending_login_store(store: dict[str, list[Any]], now: float) -> None:
    expired = [
        k
        for k, v in store.items()
        if not isinstance(v, list) or len(v) < 3 or float(v[2]) < now
    ]
    for k in expired:
        del store[k]


# on_complete(telegram_user_id, followed, error, token_info)
# token_info: access_token, refresh_token, twitch_user_id (only on success)
OAuthCompleteHandler = Callable[
    [int, Optional[list], Optional[str], Optional[dict[str, str]]],
    Awaitable[None],
]
_oauth_loop: asyncio.AbstractEventLoop | None = None
_oauth_on_complete: OAuthCompleteHandler | None = None
_oauth_twitch: Any = None
_oauth_redirect_uri: str = ""

# DonationAlerts OAuth (separate redirect + token exchange)
DonationAlertsOAuthCompleteHandler = Callable[
    [int, Optional[str], Optional[dict[str, str]]],
    Awaitable[None],
]
_da_oauth_on_complete: DonationAlertsOAuthCompleteHandler | None = None

# PostHog error-tracking Issue alerts → Telegram admins
PosthogIssueHandler = Callable[[dict[str, Any]], Awaitable[None]]
_posthog_issue_loop: asyncio.AbstractEventLoop | None = None
_posthog_issue_on_event: PosthogIssueHandler | None = None
_POSTHOG_BODY_MAX = 256_000
_EVENTSUB_BODY_MAX = 256_000

# Hostkey InvAPI API-key login notifications → Telegram admins
HostkeyLoginHandler = Callable[[dict[str, str]], Awaitable[None]]
_hostkey_login_loop: asyncio.AbstractEventLoop | None = None
_hostkey_login_on_event: HostkeyLoginHandler | None = None
_HOSTKEY_BODY_MAX = 64_000

EventSubWhisperHandler = Callable[[Any], Awaitable[None]]
EventSubGuestStarHandler = Callable[[Any], Awaitable[None]]
EventSubChannelFollowHandler = Callable[[Any], Awaitable[None]]
EventSubRevokeHandler = Callable[[str], Awaitable[None]]
_eventsub_loop: asyncio.AbstractEventLoop | None = None
_eventsub_on_whisper: EventSubWhisperHandler | None = None
_eventsub_on_guest_star: EventSubGuestStarHandler | None = None
_eventsub_on_channel_follow: EventSubChannelFollowHandler | None = None
_eventsub_on_revoke: EventSubRevokeHandler | None = None


def mark_ready() -> None:
    global _ready, _ready_at
    with _ready_lock:
        _ready = True
        _ready_at = time.time()
    _set_telegram_webhook_accepting(True)


def mark_not_ready() -> None:
    """Reject new work during graceful drain (SIGTERM / post_stop)."""
    global _ready
    with _ready_lock:
        _ready = False
    _set_telegram_webhook_accepting(False)


def is_ready() -> bool:
    with _ready_lock:
        return _ready


# Telegram Bot API webhook → Application.update_queue (webhook mode / ZDT).
_tg_webhook_loop: asyncio.AbstractEventLoop | None = None
_tg_webhook_app: Any | None = None
_tg_webhook_accept_lock = threading.Lock()
_tg_webhook_accepting = True
_PERSISTENCE_DRAIN_TIMEOUT_SEC = 20.0
_PERSISTENCE_HANDLER_TIMEOUT_SEC = 25.0


def _set_telegram_webhook_accepting(accepting: bool) -> None:
    global _tg_webhook_accepting
    with _tg_webhook_accept_lock:
        _tg_webhook_accepting = accepting


def _telegram_webhook_accepting() -> bool:
    with _tg_webhook_accept_lock:
        return _tg_webhook_accepting


def register_telegram_webhook_bridge(loop: asyncio.AbstractEventLoop, application: Any) -> None:
    """Wire health HTTP /telegram/webhook + /internal/persistence/* to the PTB app."""
    global _tg_webhook_loop, _tg_webhook_app
    _tg_webhook_loop = loop
    _tg_webhook_app = application


def _telegram_webhook_secret_ok(handler: BaseHTTPRequestHandler) -> bool:
    from config import telegram_webhook_secret

    expected = telegram_webhook_secret()
    got = (handler.headers.get("X-Telegram-Bot-Api-Secret-Token") or "").strip()
    if not expected or not got:
        return False
    return secrets.compare_digest(got, expected)


def _handle_telegram_webhook_post(handler: BaseHTTPRequestHandler) -> tuple[int, bytes]:
    if _tg_webhook_app is None or _tg_webhook_loop is None:
        return 503, b"webhook bridge not ready"
    if not _telegram_webhook_accepting():
        return 503, b"deploy persistence drain"
    if not _telegram_webhook_secret_ok(handler):
        return 403, b"forbidden"
    length = int(handler.headers.get("Content-Length") or "0")
    if length <= 0 or length > 2_000_000:
        return 400, b"bad body"
    raw = handler.rfile.read(length)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, b"invalid json"
    try:
        from telegram import Update

        update = Update.de_json(payload, _tg_webhook_app.bot)
    except Exception:
        logger.exception("telegram webhook Update.de_json failed")
        return 400, b"bad update"
    if update is None:
        return 400, b"empty update"

    def _put() -> None:
        _tg_webhook_app.update_queue.put_nowait(update)

    # Serialize acceptance with the deploy gate. Every accepted _put is then
    # scheduled before the drain coroutine closes over the queue.
    with _tg_webhook_accept_lock:
        if not _tg_webhook_accepting:
            return 503, b"deploy persistence drain"
        _tg_webhook_loop.call_soon_threadsafe(_put)
    return 200, b"ok"


def _internal_persist_authorized(handler: BaseHTTPRequestHandler) -> bool:
    from config import telegram_webhook_secret

    expected = telegram_webhook_secret()
    got = (handler.headers.get("X-Persist-Token") or "").strip()
    if not expected or not got:
        return False
    return secrets.compare_digest(got, expected)


async def _drain_persistence_for_deploy(
    application: Any, *, timeout: float = _PERSISTENCE_DRAIN_TIMEOUT_SEC
) -> None:
    """Finish accepted updates and their handlers, then write their final state."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    await asyncio.wait_for(application.update_queue.join(), timeout=timeout)

    # PTB 22.8 tracks non-blocking handlers in this same set for Application.stop.
    # asyncio.wait does not cancel them when the deploy drain budget expires.
    tasks = tuple(application._Application__create_task_tasks)
    if tasks:
        remaining = max(0.0, deadline - loop.time())
        _, pending = await asyncio.wait(tasks, timeout=remaining)
        if pending:
            raise TimeoutError(f"{len(pending)} Telegram handler tasks still running")

    await application.update_persistence()
    if application.persistence:
        await application.persistence.flush()


def _handle_persistence_handoff(handler: BaseHTTPRequestHandler) -> tuple[int, bytes]:
    if not _internal_persist_authorized(handler):
        return 403, b"forbidden"
    if _tg_webhook_app is None or _tg_webhook_loop is None:
        return 503, b"not ready"

    _set_telegram_webhook_accepting(False)

    async def _drain() -> None:
        try:
            await _drain_persistence_for_deploy(_tg_webhook_app)
        except Exception:
            # A failed pre-cutover drain leaves the old active in public service.
            _set_telegram_webhook_accepting(True)
            raise

    try:
        fut = asyncio.run_coroutine_threadsafe(_drain(), _tg_webhook_loop)
        fut.result(timeout=_PERSISTENCE_HANDLER_TIMEOUT_SEC)
    except Exception:
        logger.exception("persistence handoff failed")
        return 500, b"handoff failed"
    return 200, b"drained"


def _handle_persistence_resume(handler: BaseHTTPRequestHandler) -> tuple[int, bytes]:
    if not _internal_persist_authorized(handler):
        return 403, b"forbidden"
    _set_telegram_webhook_accepting(True)
    return 200, b"resumed"


def _handle_persistence_flush(handler: BaseHTTPRequestHandler) -> tuple[int, bytes]:
    if not _internal_persist_authorized(handler):
        return 403, b"forbidden"
    if _tg_webhook_app is None or _tg_webhook_loop is None:
        return 503, b"not ready"

    async def _flush() -> None:
        await _tg_webhook_app.update_persistence()
        if _tg_webhook_app.persistence:
            await _tg_webhook_app.persistence.flush()

    try:
        fut = asyncio.run_coroutine_threadsafe(_flush(), _tg_webhook_loop)
        fut.result(timeout=20)
    except Exception:
        logger.exception("persistence flush failed")
        return 500, b"flush failed"
    return 200, b"flushed"


def register_max_bot(db: Any) -> None:
    """Wire Max thin-bot handlers to the shared Database."""
    import max_bot

    max_bot.configure(db)


def register_health_probes(
    *,
    db_ping: Callable[[], bool],
    db: Any | None = None,
    twitch: Any | None = None,
) -> None:
    """Wire deep /health checks (DB ping) and component probes. Call once from bot post_init."""
    global _db_ping, _compilation_db, _site_twitch
    with _HEALTH_PROBES_LOCK:
        _db_ping = db_ping
    with _COMPILATION_DB_LOCK:
        _compilation_db = db
    with _SITE_TWITCH_LOCK:
        _site_twitch = twitch
    from health_probes import register_component_probes

    def _read_streams_ok_at() -> float:
        with _ready_lock:
            return float(_streams_ok_at)

    def _read_ready_at() -> float:
        with _ready_lock:
            return float(_ready_at)

    register_component_probes(
        db_ping=db_ping,
        db=db,
        streams_ok_at=_read_streams_ok_at,
        ready_at=_read_ready_at,
        is_ready=is_ready,
    )


def note_check_streams_ok() -> None:
    """Mark a successful check_streams tick (Helix poll completed without hard fail)."""
    global _streams_ok_at
    with _ready_lock:
        _streams_ok_at = time.time()


def evaluate_health() -> tuple[int, bytes]:
    """Return (HTTP status, body). Body stays ``ok`` on success for deploy curls."""
    from config import CHECK_INTERVAL

    if not is_ready():
        return 503, b"starting"

    ping = None
    with _HEALTH_PROBES_LOCK:
        ping = _db_ping
    if ping is not None:
        try:
            if not ping():
                return 503, b"db"
        except Exception:
            logger.exception("health db ping failed")
            return 503, b"db"

    now = time.time()
    with _ready_lock:
        ready_at = _ready_at
        last_ok = _streams_ok_at
    # Grace so deploy cutover succeeds before the first check_streams tick.
    grace = max(float(CHECK_INTERVAL) * 3.0, 180.0)
    stale = max(float(CHECK_INTERVAL) * 5.0, 300.0)
    if last_ok <= 0.0:
        if ready_at > 0.0 and (now - ready_at) < grace:
            return 200, b"ok"
        return 503, b"streams_never"
    if (now - last_ok) > stale:
        return 503, b"streams_stale"
    return 200, b"ok"


def evaluate_component_health(name: str) -> tuple[int, bytes]:
    """Component probe for ``/health/c/<name>`` (optional deps; not used by deploy)."""
    from health_probes import evaluate_component

    return evaluate_component(name)


def create_pending_login_state(
    telegram_user_id: int, lang: str = "en", *, purpose: str = "import"
) -> str:
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES

    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    # uuid4 CSRF nonce — not secrets.token_* (CodeQL treats those as passwords).
    state = uuid.uuid4().hex
    expires = time.time() + _PENDING_LOGIN_TTL_SEC
    with _pending_login_lock, _pending_login_file_lock():
        store = _read_pending_login_store()
        _purge_pending_login_store(store, time.time())
        store[state] = [telegram_user_id, locale, expires, purpose]
        _write_pending_login_store(store)
    return state


def pop_pending_login_state(state: str) -> tuple[int, str, str] | None:
    from i18n import DEFAULT_LOCALE

    now = time.time()
    with _pending_login_lock, _pending_login_file_lock():
        store = _read_pending_login_store()
        _purge_pending_login_store(store, now)
        item = store.pop(state, None)
        _write_pending_login_store(store)
    if not item or not isinstance(item, list) or len(item) < 3:
        return None
    if len(item) == 3:
        user_id, lang, expires = item
        purpose = "import"
    else:
        user_id, lang, expires, purpose = item[0], item[1], item[2], item[3]
    if float(expires) < now:
        return None
    return int(user_id), (lang or DEFAULT_LOCALE), str(purpose or "import")


def register_oauth_bridge(
    loop: asyncio.AbstractEventLoop,
    *,
    twitch: Any,
    redirect_uri: str,
    on_complete: OAuthCompleteHandler,
) -> None:
    global _oauth_loop, _oauth_on_complete, _oauth_twitch, _oauth_redirect_uri
    _oauth_loop = loop
    _oauth_on_complete = on_complete
    _oauth_twitch = twitch
    _oauth_redirect_uri = redirect_uri


def register_donationalerts_oauth_bridge(
    loop: asyncio.AbstractEventLoop,
    *,
    on_complete: DonationAlertsOAuthCompleteHandler,
) -> None:
    global _oauth_loop, _da_oauth_on_complete
    _oauth_loop = loop
    _da_oauth_on_complete = on_complete


def register_posthog_issue_bridge(
    loop: asyncio.AbstractEventLoop,
    on_event: PosthogIssueHandler,
) -> None:
    global _posthog_issue_loop, _posthog_issue_on_event
    _posthog_issue_loop = loop
    _posthog_issue_on_event = on_event


_audio_watch_loop: asyncio.AbstractEventLoop | None = None
_audio_watch_app: Any = None


def register_audio_watch_bridge(
    loop: asyncio.AbstractEventLoop, application: Any
) -> None:
    global _audio_watch_loop, _audio_watch_app
    _audio_watch_loop = loop
    _audio_watch_app = application


def register_hostkey_login_bridge(
    loop: asyncio.AbstractEventLoop,
    on_event: HostkeyLoginHandler,
) -> None:
    global _hostkey_login_loop, _hostkey_login_on_event
    _hostkey_login_loop = loop
    _hostkey_login_on_event = on_event


def register_eventsub_bridge(
    loop: asyncio.AbstractEventLoop,
    *,
    on_whisper: EventSubWhisperHandler,
    on_revoke: EventSubRevokeHandler,
    on_guest_star: EventSubGuestStarHandler | None = None,
    on_channel_follow: EventSubChannelFollowHandler | None = None,
) -> None:
    global _eventsub_loop, _eventsub_on_whisper, _eventsub_on_guest_star
    global _eventsub_on_channel_follow, _eventsub_on_revoke
    _eventsub_loop = loop
    _eventsub_on_whisper = on_whisper
    _eventsub_on_guest_star = on_guest_star
    _eventsub_on_channel_follow = on_channel_follow
    _eventsub_on_revoke = on_revoke


def parse_posthog_issue_payload(raw: dict[str, Any]) -> dict[str, str] | None:
    """Normalize HogFunction webhook JSON into name/description/url/kind."""
    if not isinstance(raw, dict):
        return None
    kind = ""
    name = ""
    description = ""
    url = ""
    fingerprint = ""
    status = ""
    outcome = ""
    current_bucket = ""
    baseline = ""
    # Custom body from our HogFunction inputs.body
    if any(
        k in raw
        for k in ("name", "fingerprint", "kind", "description", "title", "summary")
    ) and not isinstance(raw.get("event"), dict):
        kind = str(raw.get("kind") or raw.get("event") or "")
        name = str(raw.get("name") or raw.get("title") or "").strip()
        description = str(raw.get("description") or raw.get("summary") or "").strip()
        url = str(raw.get("url") or raw.get("report_url") or "").strip()
        fingerprint = str(raw.get("fingerprint") or raw.get("report_id") or "").strip()
        status = str(raw.get("status") or "").strip()
        outcome = str(raw.get("outcome") or "").strip()
        current_bucket = str(raw.get("current_bucket_value") or "").strip()
        baseline = str(raw.get("computed_baseline") or "").strip()
    else:
        event = raw.get("event")
        if isinstance(event, dict):
            kind = str(event.get("event") or "")
            props = event.get("properties")
            if not isinstance(props, dict):
                props = {}
            name = str(props.get("name") or props.get("title") or "").strip()
            description = str(props.get("description") or props.get("summary") or "").strip()
            fingerprint = str(props.get("fingerprint") or props.get("report_id") or "").strip()
            status = str(props.get("status") or "").strip()
            outcome = str(props.get("outcome") or "").strip()
            current_bucket = str(props.get("current_bucket_value") or "").strip()
            baseline = str(props.get("computed_baseline") or "").strip()
            url = str(
                raw.get("url")
                or props.get("url")
                or props.get("report_url")
                or ""
            ).strip()
        else:
            kind = str(raw.get("kind") or raw.get("event") or "")
            name = str(raw.get("name") or raw.get("title") or "").strip()
            description = str(raw.get("description") or raw.get("summary") or "").strip()
            url = str(raw.get("url") or raw.get("report_url") or "").strip()
            fingerprint = str(raw.get("fingerprint") or raw.get("report_id") or "").strip()
            status = str(raw.get("status") or "").strip()
            outcome = str(raw.get("outcome") or "").strip()
            current_bucket = str(raw.get("current_bucket_value") or "").strip()
            baseline = str(raw.get("computed_baseline") or "").strip()

    if kind == "$scout_report_emitted":
        if outcome and outcome != "surfaced":
            return None
        if not name and not description:
            return None
        return {
            "kind": "report",
            "name": name or "Report",
            "description": description,
            "url": url,
            "fingerprint": fingerprint,
            "status": status,
        }

    allowed = {
        "$error_tracking_issue_created",
        "$error_tracking_issue_reopened",
        "$error_tracking_issue_spiking",
        "created",
        "reopened",
        "spiking",
    }
    if kind and kind not in allowed:
        return None
    if not name and not description and not fingerprint:
        return None
    if kind in ("$error_tracking_issue_spiking", "spiking"):
        kind_key = "spiking"
    elif kind in ("$error_tracking_issue_reopened", "reopened"):
        kind_key = "reopened"
    else:
        kind_key = "created"
    out = {
        "kind": kind_key,
        "name": name or fingerprint or "Issue",
        "description": description,
        "url": url,
        "fingerprint": fingerprint,
        "status": status,
    }
    if kind_key == "spiking":
        if current_bucket:
            out["current_bucket_value"] = current_bucket
        if baseline:
            out["computed_baseline"] = baseline
    return out


def _schedule_posthog_issue(payload: dict[str, str]) -> None:
    if _posthog_issue_loop is None or _posthog_issue_on_event is None:
        logger.error("PostHog issue webhook with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _posthog_issue_on_event(payload),
        _posthog_issue_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("PostHog issue notify failed")

    fut.add_done_callback(_done)


def _posthog_webhook_authorized(handler: BaseHTTPRequestHandler) -> bool:
    from config import POSTHOG_ISSUE_WEBHOOK_SECRET

    secret = POSTHOG_ISSUE_WEBHOOK_SECRET
    if not secret:
        return False
    auth = handler.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if secrets.compare_digest(token, secret):
            return True
    query = parse_qs(urlparse(handler.path).query)
    token = (query.get("token") or [""])[0]
    if token and secrets.compare_digest(token, secret):
        return True
    return False


_AUDIO_WATCH_BODY_MAX = 2048


def _handle_audio_watch_post(
    handler: BaseHTTPRequestHandler,
) -> tuple[int, bytes]:
    from audio_watch import process_audio_watch_event

    length_raw = handler.headers.get("Content-Length") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        return 400, b'{"ok":false,"error":"bad_request"}'
    if length < 0 or length > _AUDIO_WATCH_BODY_MAX:
        return 413, b'{"ok":false,"error":"payload_too_large"}'
    try:
        body = handler.rfile.read(length)
        raw = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, b'{"ok":false,"error":"bad_request"}'
    if not isinstance(raw, dict):
        return 400, b'{"ok":false,"error":"bad_request"}'
    db = _compilation_db
    if db is None:
        return 503, b'{"ok":false,"error":"unavailable"}'
    auth = handler.headers.get("Authorization") or ""
    token = ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if not token:
        token = str(raw.get("token") or "").strip()
    event = str(raw.get("event") or "").strip()
    status = str(raw.get("status") or "").strip()
    code, payload = process_audio_watch_event(
        db, token=token, event=event, status=status
    )
    if code == 409 and payload.get("owner_id"):
        _schedule_audio_watch_chat_auth(int(payload["owner_id"]))
    elif payload.get("deliver"):
        delivered = _run_audio_watch_delivery(
            int(payload["owner_id"]),
            str(payload.get("event") or ""),
            str(payload.get("dest") or "telegram"),
        )
        if not delivered:
            return 502, b'{"ok":false,"error":"delivery_failed"}'
    out = {k: v for k, v in payload.items() if k not in ("owner_id", "deliver", "dest", "event")}
    if "ok" not in out:
        out["ok"] = code < 400
    return code, json.dumps(out, separators=(",", ":")).encode("utf-8")


def _schedule_audio_watch_chat_auth(owner_id: int) -> None:
    if _audio_watch_loop is None or _audio_watch_app is None:
        return
    from handlers.audio_watch import notify_audio_watch_chat_auth

    fut = asyncio.run_coroutine_threadsafe(
        notify_audio_watch_chat_auth(_audio_watch_app, owner_id),
        _audio_watch_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("audio_watch chat-auth notify failed")

    fut.add_done_callback(_done)


def _run_audio_watch_delivery(owner_id: int, event: str, dest: str) -> bool:
    if _audio_watch_loop is None or _audio_watch_app is None:
        return False
    from audio_watch import deliver_audio_watch

    fut = asyncio.run_coroutine_threadsafe(
        deliver_audio_watch(
            _audio_watch_app, owner_id=owner_id, event=event, dest=dest
        ),
        _audio_watch_loop,
    )
    try:
        return bool(fut.result(timeout=20))
    except Exception:
        logger.exception("audio_watch delivery failed")
        return False


def _handle_posthog_issue_post(
    handler: BaseHTTPRequestHandler,
) -> tuple[int, bytes]:
    if not _posthog_webhook_authorized(handler):
        return 401, b"unauthorized"
    length_raw = handler.headers.get("Content-Length") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        return 400, b"bad content-length"
    if length < 0 or length > _POSTHOG_BODY_MAX:
        return 413, b"payload too large"
    try:
        body = handler.rfile.read(length)
        raw = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, b"invalid json"
    if not isinstance(raw, dict):
        return 400, b"expected object"
    parsed = parse_posthog_issue_payload(raw)
    if not parsed:
        return 204, b""
    _schedule_posthog_issue(parsed)
    return 202, b"accepted"


def parse_hostkey_login_payload(raw: dict[str, Any]) -> dict[str, str]:
    """Normalize Hostkey InvAPI API-key login webhook into admin-facing fields.

    Hostkey documents email / IP / success / time for usage history but does not
    publish the outbound webhook schema — accept common key aliases.
    """
    if not isinstance(raw, dict):
        return {"ip": "", "email": "", "success": "", "time": "", "key_name": "", "detail": ""}

    def _pick(*keys: str) -> str:
        for key in keys:
            val = raw.get(key)
            if val is None:
                continue
            text = str(val).strip()
            if text:
                return text
        return ""

    ip = _pick("ip", "ip_address", "remote_ip", "client_ip", "addr")
    email = _pick("email", "user_email", "login", "user")
    success = _pick("success", "status", "result", "ok")
    when = _pick("time", "datetime", "date", "created_at", "ts", "timestamp")
    key_name = _pick("key_name", "name", "api_key_name", "key")
    known = {"ip", "ip_address", "remote_ip", "client_ip", "addr", "email",
             "user_email", "login", "user", "success", "status", "result", "ok",
             "time", "datetime", "date", "created_at", "ts", "timestamp",
             "key_name", "name", "api_key_name", "key"}
    extras: list[str] = []
    for key, val in raw.items():
        if key in known or val is None:
            continue
        text = str(val).strip()
        if not text or len(text) > 200:
            continue
        extras.append(f"{key}={text}")
    detail = "; ".join(extras[:12])
    return {
        "ip": ip,
        "email": email,
        "success": success,
        "time": when,
        "key_name": key_name,
        "detail": detail,
    }


def _schedule_hostkey_login(payload: dict[str, str]) -> None:
    if _hostkey_login_loop is None or _hostkey_login_on_event is None:
        logger.error("Hostkey login webhook with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _hostkey_login_on_event(payload),
        _hostkey_login_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("Hostkey login notify failed")

    fut.add_done_callback(_done)


def _hostkey_webhook_authorized(handler: BaseHTTPRequestHandler) -> bool:
    from config import HOSTKEY_LOGIN_WEBHOOK_SECRET

    secret = HOSTKEY_LOGIN_WEBHOOK_SECRET
    if not secret:
        return False
    auth = handler.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if secrets.compare_digest(token, secret):
            return True
    query = parse_qs(urlparse(handler.path).query)
    token = (query.get("token") or [""])[0]
    if token and secrets.compare_digest(token, secret):
        return True
    return False


def _parse_hostkey_body(body: bytes, content_type: str) -> dict[str, Any]:
    """Accept JSON or form-urlencoded Hostkey payloads."""
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in ("application/x-www-form-urlencoded", "multipart/form-data"):
        parsed = parse_qs(text, keep_blank_values=False)
        return {k: (v[0] if len(v) == 1 else v) for k, v in parsed.items()}
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        # Fallback: treat as form body even without content-type.
        parsed = parse_qs(text, keep_blank_values=False)
        if parsed:
            return {k: (v[0] if len(v) == 1 else v) for k, v in parsed.items()}
        return {"raw": text[:2000]}
    if isinstance(raw, dict):
        return raw
    return {"raw": text[:2000]}


def _handle_hostkey_login_post(
    handler: BaseHTTPRequestHandler,
) -> tuple[int, bytes]:
    if not _hostkey_webhook_authorized(handler):
        return 401, b"unauthorized"
    length_raw = handler.headers.get("Content-Length") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        return 400, b"bad content-length"
    if length < 0 or length > _HOSTKEY_BODY_MAX:
        return 413, b"payload too large"
    try:
        body = handler.rfile.read(length) if length else b""
    except OSError:
        return 400, b"bad body"
    raw = _parse_hostkey_body(body, handler.headers.get("Content-Type") or "")
    # Merge query params (except auth token) so GET-style fields still land.
    query = parse_qs(urlparse(handler.path).query)
    for key, values in query.items():
        if key == "token" or key in raw:
            continue
        if values:
            raw[key] = values[0]
    parsed = parse_hostkey_login_payload(raw)
    _schedule_hostkey_login(parsed)
    return 202, b"accepted"


def _schedule_eventsub_whisper(event: Any) -> None:
    if _eventsub_loop is None or _eventsub_on_whisper is None:
        logger.error("EventSub whisper with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _eventsub_on_whisper(event),
        _eventsub_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("EventSub whisper notify failed")

    fut.add_done_callback(_done)


def _schedule_eventsub_guest_star(event: Any) -> None:
    if _eventsub_loop is None or _eventsub_on_guest_star is None:
        logger.error("EventSub Guest Star with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _eventsub_on_guest_star(event),
        _eventsub_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("EventSub Guest Star notify failed")

    fut.add_done_callback(_done)


def _schedule_eventsub_channel_follow(event: Any) -> None:
    if _eventsub_loop is None or _eventsub_on_channel_follow is None:
        logger.error("EventSub channel.follow with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _eventsub_on_channel_follow(event),
        _eventsub_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("EventSub channel.follow notify failed")

    fut.add_done_callback(_done)


def _schedule_eventsub_revoke(twitch_user_id: str) -> None:
    if not twitch_user_id:
        return
    if _eventsub_loop is None or _eventsub_on_revoke is None:
        logger.error("EventSub revocation with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _eventsub_on_revoke(twitch_user_id),
        _eventsub_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("EventSub revocation handler failed")

    fut.add_done_callback(_done)


def _handle_eventsub_post(
    handler: BaseHTTPRequestHandler,
) -> tuple[int, bytes, str]:
    from eventsub import eventsub_secret, handle_eventsub_post

    length_raw = handler.headers.get("Content-Length") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        return 400, b"bad content-length", "text/plain"
    if length < 0 or length > _EVENTSUB_BODY_MAX:
        return 413, b"payload too large", "text/plain"
    body = handler.rfile.read(length)
    result = handle_eventsub_post(
        headers=handler.headers,
        body=body,
        secret=eventsub_secret(),
    )
    if result.whisper is not None:
        _schedule_eventsub_whisper(result.whisper)
    if result.guest_star is not None:
        _schedule_eventsub_guest_star(result.guest_star)
    if result.channel_follow is not None:
        _schedule_eventsub_channel_follow(result.channel_follow)
    if result.revoked_user_id:
        _schedule_eventsub_revoke(result.revoked_user_id)
    return result.status, result.body, result.content_type


def _read_hook_body(
    handler: BaseHTTPRequestHandler, *, max_bytes: int
) -> tuple[int, bytes] | tuple[None, bytes]:
    length_raw = handler.headers.get("Content-Length") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        return 400, b"bad content-length"
    if length < 0 or length > max_bytes:
        return 413, b"payload too large"
    return None, handler.rfile.read(length)


def _handle_max_updates_post(handler: BaseHTTPRequestHandler) -> tuple[int, bytes]:
    import max_bot

    err, body = _read_hook_body(handler, max_bytes=_EVENTSUB_BODY_MAX)
    if err is not None:
        return err, body
    return max_bot.handle_updates_post(headers=handler.headers, body=body)


def _handle_max_ingest_post(
    handler: BaseHTTPRequestHandler, path: str
) -> tuple[int, bytes]:
    import max_bot

    public_id = max_bot.parse_ingest_public_id(path)
    if not public_id:
        return 404, b"not found"
    err, body = _read_hook_body(handler, max_bytes=_EVENTSUB_BODY_MAX)
    if err is not None:
        return err, body
    return max_bot.handle_ingest_post(
        public_id, headers=handler.headers, body=body
    )


def _schedule_oauth_complete(
    telegram_user_id: int,
    followed: list[dict[str, Any]] | None,
    error: str | None,
    token_info: dict[str, str] | None = None,
) -> None:
    if _oauth_loop is None or _oauth_on_complete is None:
        logger.error("OAuth complete with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _oauth_on_complete(telegram_user_id, followed, error, token_info),
        _oauth_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("OAuth on_complete failed for user %s", telegram_user_id)

    fut.add_done_callback(_done)


def _schedule_donationalerts_oauth_complete(
    telegram_user_id: int,
    error: str | None,
    token_info: dict[str, str] | None = None,
) -> None:
    if _oauth_loop is None or _da_oauth_on_complete is None:
        logger.error("DonationAlerts OAuth complete with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _da_oauth_on_complete(telegram_user_id, error, token_info),
        _oauth_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception(
                "DonationAlerts OAuth on_complete failed for user %s", telegram_user_id
            )

    fut.add_done_callback(_done)


def _premium_channel_tip_page(lang: str) -> bytes:
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, t

    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    title = t("premium_channel_badge_title", locale)
    return _html_page(title, title)


def _handle_twitch_oauth(query: dict[str, list[str]]) -> tuple[int, bytes, str]:
    from i18n import DEFAULT_LOCALE, t

    err = (query.get("error") or [""])[0]
    state = (query.get("state") or [""])[0]
    code = (query.get("code") or [""])[0]
    pending = pop_pending_login_state(state) if state else None
    lang = DEFAULT_LOCALE
    telegram_user_id: int | None = None
    purpose = "import"
    if pending:
        telegram_user_id, lang, purpose = pending
    if telegram_user_id is None:
        body = _html_page(
            t("oauth_web_expired_title", lang),
            t("oauth_web_expired_body", lang),
        )
        return 400, body, "text/html; charset=utf-8"
    if err:
        _schedule_oauth_complete(telegram_user_id, None, err)
        body = _html_page(
            t("oauth_web_cancelled_title", lang),
            t("oauth_web_cancelled_body", lang),
        )
        return 200, body, "text/html; charset=utf-8"
    if not code or not _oauth_twitch or not _oauth_redirect_uri:
        _schedule_oauth_complete(telegram_user_id, None, "missing_code")
        body = _html_page(
            t("oauth_web_failed_title", lang),
            t("oauth_web_failed_body", lang),
        )
        return 400, body, "text/html; charset=utf-8"
    try:
        token_data = _oauth_twitch.exchange_code(code, redirect_uri=_oauth_redirect_uri)
        access = token_data.get("access_token") or ""
        refresh = token_data.get("refresh_token") or ""
        user = _oauth_twitch.get_token_user(access)
        if not user:
            raise RuntimeError("no_user")
        twitch_user_id = str(user["id"])
        twitch_login = str(user.get("login") or "")
        if purpose in (
            "schedule",
            "premium",
            "premium_channel",
            "whispers",
            "chat",
            "follow_monitor",
            "channel_stats",
            "reauth",
            "ai_clips",
        ):
            followed = []
        else:
            followed = _oauth_twitch.get_followed_channels(access, twitch_user_id)
    except Exception as exc:
        # Do not log exc str — may echo OAuth code / tokens.
        logger.warning(
            "Twitch OAuth failed (purpose=%s): %s", purpose, type(exc).__name__
        )
        _schedule_oauth_complete(telegram_user_id, None, "twitch_api")
        body = _html_page(
            t("oauth_web_failed_title", lang),
            t("oauth_web_failed_body", lang),
        )
        return 500, body, "text/html; charset=utf-8"
    token_info = {
        "access_token": access,
        "refresh_token": refresh,
        "twitch_user_id": twitch_user_id,
        "twitch_login": twitch_login,
        "twitch_display_name": str(user.get("display_name") or twitch_login),
        "purpose": purpose,
    }
    _schedule_oauth_complete(telegram_user_id, followed, None, token_info)
    body = _html_page(
        t("oauth_web_done_title", lang),
        t("oauth_web_done_body", lang),
    )
    return 200, body, "text/html; charset=utf-8"


def _handle_donationalerts_oauth(query: dict[str, list[str]]) -> tuple[int, bytes, str]:
    import donationalerts as da
    from i18n import DEFAULT_LOCALE, t

    err = (query.get("error") or [""])[0]
    state = (query.get("state") or [""])[0]
    code = (query.get("code") or [""])[0]
    pending = pop_pending_login_state(state) if state else None
    lang = DEFAULT_LOCALE
    telegram_user_id: int | None = None
    purpose = ""
    if pending:
        telegram_user_id, lang, purpose = pending
    if telegram_user_id is None or purpose != "donationalerts":
        body = _html_page(
            t("oauth_web_expired_title", lang),
            t("oauth_web_expired_body", lang),
        )
        return 400, body, "text/html; charset=utf-8"
    if err:
        _schedule_donationalerts_oauth_complete(telegram_user_id, err)
        body = _html_page(
            t("oauth_web_cancelled_title", lang),
            t("oauth_web_cancelled_body", lang),
        )
        return 200, body, "text/html; charset=utf-8"
    if not code or not da.configured():
        _schedule_donationalerts_oauth_complete(telegram_user_id, "missing_code")
        body = _html_page(
            t("oauth_web_failed_title", lang),
            t("oauth_web_failed_body", lang),
        )
        return 400, body, "text/html; charset=utf-8"
    try:
        token_data = da.exchange_code(code)
        access = str(token_data.get("access_token") or "")
        refresh = str(token_data.get("refresh_token") or "")
        expires_in = int(token_data.get("expires_in") or 0)
        user = da.fetch_user(access)
        da_user_id = str(user.get("id") or "")
        da_code = str(user.get("code") or "")
        if not access or not refresh or not da_user_id:
            raise RuntimeError("incomplete_token")
        token_info = {
            "purpose": "donationalerts",
            "access_token": access,
            "refresh_token": refresh,
            "access_expires_at": str(
                int(time.time()) + expires_in if expires_in > 0 else 0
            ),
            "da_user_id": da_user_id,
            "da_code": da_code,
        }
    except Exception as exc:
        logger.warning(
            "DonationAlerts OAuth failed: %s", type(exc).__name__
        )
        _schedule_donationalerts_oauth_complete(telegram_user_id, "da_api")
        body = _html_page(
            t("oauth_web_failed_title", lang),
            t("oauth_web_failed_body", lang),
        )
        return 400, body, "text/html; charset=utf-8"
    _schedule_donationalerts_oauth_complete(telegram_user_id, None, token_info)
    body = _html_page(
        t("oauth_web_done_title", lang),
        t("oauth_web_done_body", lang),
    )
    return 200, body, "text/html; charset=utf-8"


def _html_page(title: str, message: str) -> bytes:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{safe_title}</title></head>"
        "<body style='font-family:sans-serif;text-align:center;padding:3rem'>"
        f"<h1>{safe_title}</h1><p>{safe_msg}</p></body></html>"
    ).encode("utf-8")


def _placeholders_page(lang: str) -> bytes:
    from i18n import t
    from web_site import normalize_lang, wrap_doc_page

    loc = normalize_lang(lang)
    title = t("placeholders_page_title", loc)
    intro = t("placeholders_page_intro", loc)
    # Body already contains safe HTML tags from i18n; tokens use literal braces.
    body = t("placeholders_page_body", loc)
    return wrap_doc_page(
        lang=loc,
        title=title,
        hero=title,
        lead=intro,
        content_html=f"<p>{html.escape(intro)}</p>{body}",
        nav_current="",
        path="/placeholders",
    )


def _privacy_page(lang: str) -> bytes:
    from i18n import t
    from web_site import normalize_lang, wrap_doc_page

    loc = normalize_lang(lang)
    title = t("privacy_page_title", loc)
    intro = t("privacy_page_intro", loc)
    body = t("privacy_page_body", loc)
    return wrap_doc_page(
        lang=loc,
        title=title,
        hero=title,
        lead=intro,
        content_html=f"<p>{html.escape(intro)}</p>{body}",
        nav_current="",
        path="/privacy",
    )


_OUTBOUND_WEBHOOK_DOC = (
    Path(__file__).resolve().parent / "docs" / "outbound-webhook.md"
).resolve()
_WEBHOOK_DOC_GITHUB_BLOB = (
    "https://github.com/Marfa/twitch-telegram-bot/blob/main/"
)
_MD_INLINE_RE = re.compile(
    r"`([^`]+)`"
    r"|\[([^\]]+)\]\(([^)]+)\)"
    r"|\*\*([^*]+)\*\*"
)
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
_MD_OL_RE = re.compile(r"^\d+\.\s+(.*)$")
_MD_UL_RE = re.compile(r"^[-*]\s+(.*)$")
_MD_HR_RE = re.compile(r"^---+$")
_MD_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{3,}")


def _webhook_doc_href(url: str) -> str:
    """Map relative links from docs/outbound-webhook.md to GitHub blob URLs."""
    u = (url or "").strip()
    if not u or u.startswith(("http://", "https://", "mailto:", "#")):
        return u
    if u.startswith("../"):
        return _WEBHOOK_DOC_GITHUB_BLOB + u[3:]
    return _WEBHOOK_DOC_GITHUB_BLOB + "docs/" + u.lstrip("/")


def _md_inline(text: str) -> str:
    parts: list[str] = []
    last = 0
    for m in _MD_INLINE_RE.finditer(text):
        parts.append(html.escape(text[last : m.start()]))
        if m.group(1) is not None:
            parts.append(f"<code>{html.escape(m.group(1))}</code>")
        elif m.group(2) is not None:
            href = html.escape(_webhook_doc_href(m.group(3)), quote=True)
            parts.append(f'<a href="{href}">{html.escape(m.group(2))}</a>')
        else:
            parts.append(f"<strong>{html.escape(m.group(4))}</strong>")
        last = m.end()
    parts.append(html.escape(text[last:]))
    return "".join(parts)


def _md_table_cells(row: str) -> list[str]:
    body = row.strip().strip("|")
    return [c.strip() for c in body.split("|")]


def _markdown_doc_to_html(md: str) -> str:
    """Subset renderer for docs/outbound-webhook.md (headings/lists/tables/fences)."""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    def _para_html(chunk: list[str]) -> str:
        bits: list[str] = []
        for j, ln in enumerate(chunk):
            if j:
                bits.append("<br>\n" if chunk[j - 1].endswith("  ") else " ")
            bits.append(_md_inline(ln.rstrip()))
        return f"<p>{''.join(bits)}</p>"

    while i < n:
        line = lines[i]
        if line.startswith("```"):
            i += 1
            buf: list[str] = []
            while i < n and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(
                "<pre><code>" + html.escape("\n".join(buf)) + "</code></pre>"
            )
            continue
        if _MD_HR_RE.match(line.strip()):
            out.append("<hr>")
            i += 1
            continue
        hm = _MD_HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            out.append(f"<h{level}>{_md_inline(hm.group(2))}</h{level}>")
            i += 1
            continue
        if (
            "|" in line
            and i + 1 < n
            and _MD_TABLE_SEP_RE.match(lines[i + 1].strip())
        ):
            rows = [line]
            i += 1
            while i < n and "|" in lines[i]:
                rows.append(lines[i])
                i += 1
            header = _md_table_cells(rows[0])
            body_rows = [_md_table_cells(r) for r in rows[2:]]
            thead = "".join(f"<th>{_md_inline(c)}</th>" for c in header)
            tbody = "".join(
                "<tr>"
                + "".join(f"<td>{_md_inline(c)}</td>" for c in row)
                + "</tr>"
                for row in body_rows
            )
            out.append(
                f"<table><thead><tr>{thead}</tr></thead>"
                f"<tbody>{tbody}</tbody></table>"
            )
            continue
        om = _MD_OL_RE.match(line)
        if om:
            items: list[str] = []
            while i < n:
                m = _MD_OL_RE.match(lines[i])
                if not m:
                    break
                items.append(m.group(1))
                i += 1
            out.append(
                "<ol>"
                + "".join(f"<li>{_md_inline(it)}</li>" for it in items)
                + "</ol>"
            )
            continue
        um = _MD_UL_RE.match(line)
        if um:
            items = []
            while i < n:
                m = _MD_UL_RE.match(lines[i])
                if not m:
                    break
                items.append(m.group(1))
                i += 1
            out.append(
                "<ul>"
                + "".join(f"<li>{_md_inline(it)}</li>" for it in items)
                + "</ul>"
            )
            continue
        if not line.strip():
            i += 1
            continue
        chunk = []
        while i < n and lines[i].strip():
            cur = lines[i]
            if (
                cur.startswith("```")
                or _MD_HR_RE.match(cur.strip())
                or _MD_HEADING_RE.match(cur)
                or _MD_OL_RE.match(cur)
                or _MD_UL_RE.match(cur)
                or (
                    "|" in cur
                    and i + 1 < n
                    and _MD_TABLE_SEP_RE.match(lines[i + 1].strip())
                )
            ):
                break
            chunk.append(cur)
            i += 1
        if chunk:
            out.append(_para_html(chunk))
    return "\n".join(out)


def _webhook_docs_page(lang: str = "en") -> bytes | None:
    """Serve docs/outbound-webhook.md as rendered HTML for integrators."""
    import web_site

    try:
        raw = _OUTBOUND_WEBHOOK_DOC.read_text(encoding="utf-8")
    except OSError:
        return None
    body = _markdown_doc_to_html(raw)
    return web_site.webhook_docs_page(lang, body)


def _guide_page(lang: str) -> bytes | None:
    import web_site

    return web_site.guide_page(lang)


def _request_lang(handler: BaseHTTPRequestHandler) -> str:
    """Locale from ?lang= only. Bare public URLs stay EN (stable canonical)."""
    import web_site

    query = parse_qs(urlparse(handler.path).query)
    raw = (query.get("lang") or [None])[0]
    return web_site.normalize_lang(raw)


def _pick_live_premium_login() -> str | None:
    """Any live Premium channel (config promo + paid), including demo/promo logins.

    Cached briefly so the site widget does not hammer Helix on every page view.
    """
    global _live_premium_cache
    now = time.monotonic()
    with _LIVE_PREMIUM_LOCK:
        cached_at, cached_login = _live_premium_cache
        if now - cached_at < _LIVE_PREMIUM_CACHE_TTL_SEC:
            return cached_login

    with _COMPILATION_DB_LOCK:
        db = _compilation_db
    with _SITE_TWITCH_LOCK:
        twitch = _site_twitch
    login: str | None = None
    if db is not None and twitch is not None:
        try:
            import premium as prem

            candidates = [
                str(c).strip().lower()
                for c in (prem.list_promo_channel_logins(db) or [])
                if str(c).strip()
            ]
            if not candidates:
                candidates = [prem.twitch_channel_login() or "marfapr"]
            # Stable shuffle by minute so pages agree within a short window.
            seed = int(time.time() // 60)
            order = sorted(
                candidates,
                key=lambda c: (hash((c, seed)) & 0xFFFFFFFF),
            )
            users = twitch.get_users_by_login(order)
            ids = [
                str(users[c]["id"])
                for c in order
                if c in users and users[c].get("id")
            ]
            if ids:
                live = twitch.get_live_streams(ids)
                for c in order:
                    user = users.get(c)
                    if not user:
                        continue
                    uid = str(user.get("id") or "")
                    if uid and uid in live:
                        login = str(user.get("login") or c).lower()
                        break
        except Exception:
            logger.exception("live premium channel lookup failed")
            login = None

    with _LIVE_PREMIUM_LOCK:
        _live_premium_cache = (time.monotonic(), login)
    return login


def _live_premium_json() -> bytes:
    login = _pick_live_premium_login()
    payload = {"login": login}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _send_bytes(
    handler: BaseHTTPRequestHandler,
    body: bytes,
    *,
    content_type: str,
    cache_control: str | None = None,
    status: int = 200,
) -> None:
    # Header values must stay CRLF-free (response-splitting).
    ctype = (content_type or "application/octet-stream").replace("\r", "").replace(
        "\n", ""
    )
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    if cache_control:
        cc = cache_control.replace("\r", "").replace("\n", "")
        handler.send_header("Cache-Control", cc)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    # HEAD must mirror GET status/headers without a body (SEO crawlers).
    if getattr(handler, "command", "GET") == "HEAD":
        return
    handler.wfile.write(body)


def _parse_expires_at(raw: str) -> float | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _safe_compilation_token(raw: str) -> str | None:
    """Rebuild token from an allowlist so CodeQL treats it as sanitized."""
    if not (20 <= len(raw) <= 64):
        return None
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    out: list[str] = []
    for ch in raw:
        if ch not in allowed:
            return None
        out.append(ch)
    return "".join(out)


_VOD_PROXY_PATH_RE = re.compile(
    r"^/vod/p/([A-Za-z0-9_.\-]{10,300})"
    r"(?:/(master\.m3u8|storyboard\.json|v/(\d{1,2})\.m3u8|seg/([A-Za-z0-9_.\-]{10,4200})))?$"
)


def _send_vod_html(
    handler: BaseHTTPRequestHandler, body: bytes, *, status: int = 200
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Robots-Tag", "noindex, nofollow")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if getattr(handler, "command", "GET") != "HEAD":
        handler.wfile.write(body)


def _try_serve_vod_proxy(handler: BaseHTTPRequestHandler, path: str) -> bool:
    """Serve Proxy VOD pages/playlists/segments. True if handled."""
    m = _VOD_PROXY_PATH_RE.match(path)
    if not m:
        return False
    import vod_proxy

    token = m.group(1)
    payload, expired = vod_proxy.parse_page_token_detailed(token)
    lang = str((payload or {}).get("l") or "en")
    txt = vod_proxy.page_text(lang)
    if payload is None:
        _send_vod_html(
            handler,
            vod_proxy.message_page_html(lang=lang, message=txt["unavailable"]),
            status=404,
        )
        return True
    if expired:
        if m.group(2) is None:
            _send_vod_html(
                handler,
                vod_proxy.message_page_html(
                    lang=lang, message=txt["expired"], title=txt["expired"]
                ),
                status=410,
            )
        else:
            handler.send_response(410)
            handler.end_headers()
        return True
    vod_id = str(payload.get("v") or "")
    sub = m.group(2)
    if sub is None:
        try:
            info = vod_proxy.get_vod_info(vod_id)
        except Exception:
            logger.exception("vod proxy info failed vod=%s", vod_id)
            _send_vod_html(
                handler,
                vod_proxy.message_page_html(lang=lang, message=txt["unavailable"]),
                status=502,
            )
            return True
        if info is None:
            _send_vod_html(
                handler,
                vod_proxy.message_page_html(lang=lang, message=txt["unavailable"]),
                status=404,
            )
            return True
        # Chapters from the bot's own category marks, when this broadcast
        # was tracked live (stream_id comes from GQL broadcast{id}).
        chapters: list = []
        with _COMPILATION_DB_LOCK:
            vod_db = _compilation_db
        if vod_db is not None and info.get("stream_id"):
            try:
                marks = vod_db.list_stream_category_marks(
                    stream_id=str(info["stream_id"])
                )
                chapters = vod_proxy.build_chapters(
                    marks,
                    stream_start_ts=info.get("created_at"),
                    duration_sec=int(info.get("duration_sec") or 0),
                    fallback_game=str(info.get("game") or ""),
                )
            except Exception:
                logger.exception("vod chapters failed vod=%s", vod_id)
        _send_vod_html(
            handler,
            vod_proxy.vod_page_html(
                info=info, token=token, lang=lang, chapters=chapters
            ),
        )
        return True
    base = f"/vod/p/{token}"
    try:
        if sub == "storyboard.json":
            body_json = vod_proxy.build_storyboard_json(vod_id, f"{base}/seg/")
            if body_json is None:
                handler.send_response(404)
                handler.end_headers()
                return True
            _send_bytes(
                handler,
                body_json.encode("utf-8"),
                content_type="application/json; charset=utf-8",
                cache_control="private, max-age=3600",
            )
            return True
        if sub == "master.m3u8":
            body = vod_proxy.build_master_playlist(vod_id, base).encode("utf-8")
            _send_bytes(
                handler,
                body,
                content_type="application/vnd.apple.mpegurl; charset=utf-8",
                cache_control="no-store",
            )
            return True
        if m.group(3) is not None:
            body = vod_proxy.build_variant_playlist(
                vod_id, int(m.group(3)), f"{base}/seg/"
            ).encode("utf-8")
            _send_bytes(
                handler,
                body,
                content_type="application/vnd.apple.mpegurl; charset=utf-8",
                cache_control="no-store",
            )
            return True
    except vod_proxy.VodUnavailable as exc:
        handler.send_response(403 if exc.reason == "forbidden" else 404)
        handler.end_headers()
        return True
    except IndexError:
        handler.send_response(404)
        handler.end_headers()
        return True
    except Exception:
        logger.exception("vod proxy playlist failed vod=%s sub=%s", vod_id, sub)
        handler.send_response(502)
        handler.end_headers()
        return True
    # Segment stream.
    url = vod_proxy.decode_segment_ref(m.group(4) or "")
    if url is None:
        handler.send_response(403)
        handler.end_headers()
        return True
    if not vod_proxy.acquire_segment_slot():
        handler.send_response(503)
        handler.send_header("Retry-After", "5")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    resp = None
    try:
        resp = vod_proxy.open_segment(url)
        if resp.status_code != 200:
            handler.send_response(resp.status_code)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return True
        handler.send_response(200)
        # Upstream header values must stay CRLF-free (response-splitting).
        ctype = (resp.headers.get("Content-Type") or "video/MP2T").replace(
            "\r", ""
        ).replace("\n", "")
        handler.send_header("Content-Type", ctype or "video/MP2T")
        handler.send_header("Cache-Control", "private, max-age=3600")
        length = (resp.headers.get("Content-Length") or "").strip()
        if length.isdigit():
            handler.send_header("Content-Length", length)
        handler.end_headers()
        if getattr(handler, "command", "GET") == "HEAD":
            return True
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if chunk:
                handler.wfile.write(chunk)
        return True
    except (BrokenPipeError, ConnectionResetError):
        return True
    except Exception:
        logger.exception("vod proxy segment failed vod=%s", vod_id)
        if not handler._response_started:
            handler.send_response(502)
            handler.end_headers()
        return True
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        vod_proxy.release_segment_slot()


def _try_serve_clip_compilation(handler: BaseHTTPRequestHandler, path: str) -> bool:
    """Stream /media/compilations/{token}.mp4 if done and not expired. True if handled."""
    m = _COMPILATION_TOKEN_RE.match(path)
    if not m:
        return False
    token = _safe_compilation_token(m.group(1))
    if token is None:
        handler.send_response(404)
        handler.end_headers()
        return True
    with _COMPILATION_DB_LOCK:
        db = _compilation_db
    if db is None:
        handler.send_response(503)
        handler.end_headers()
        return True
    try:
        job = db.get_clip_compilation_by_token(token)
    except Exception:
        logger.exception("clip compilation lookup failed token=%s", token[:8])
        handler.send_response(500)
        handler.end_headers()
        return True
    if not job or job.status != "done":
        handler.send_response(404)
        handler.end_headers()
        return True
    exp_ts = _parse_expires_at(job.expires_at)
    if exp_ts is not None and exp_ts <= time.time():
        handler.send_response(404)
        handler.end_headers()
        return True
    # Resolve via directory listing + exact name match (no path join from request).
    wanted = f"{token}.mp4"
    file_path: Path | None = None
    try:
        from clip_compilation import compilations_root

        root = compilations_root().resolve()
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_file() and entry.name == wanted:
                    file_path = Path(entry.path)
                    break
    except OSError:
        file_path = None
    if file_path is None:
        handler.send_response(404)
        handler.end_headers()
        return True
    size = file_path.stat().st_size
    handler.send_response(200)
    handler.send_header("Content-Type", "video/mp4")
    # Fixed name — token must not enter response headers (response-splitting).
    handler.send_header("Content-Disposition", 'attachment; filename="compilation.mp4"')
    handler.send_header("Cache-Control", "private, max-age=3600")
    handler.send_header("Content-Length", str(size))
    handler.end_headers()
    if handler.command == "HEAD":
        return True
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            handler.wfile.write(chunk)
    return True


def _try_serve_site_static(handler: BaseHTTPRequestHandler, path: str) -> bool:
    """Serve /site/*, /assets/*, favicon, sitemap, robots, llms.txt. True if handled."""
    import web_site

    if path == "/favicon.ico":
        got = web_site.read_site_file("favicon.ico")
        if not got:
            return False
        body, ctype = got
        _send_bytes(handler, body, content_type=ctype, cache_control="public, max-age=86400")
        return True
    if path == "/sitemap.xml":
        body = web_site.sitemap_bytes()
        if body is None:
            return False
        _send_bytes(
            handler,
            body,
            content_type="application/xml; charset=utf-8",
            cache_control="public, max-age=3600",
        )
        return True
    if path == "/robots.txt":
        body = web_site.robots_bytes()
        if body is None:
            return False
        _send_bytes(
            handler,
            body,
            content_type="text/plain; charset=utf-8",
            cache_control="public, max-age=3600",
        )
        return True
    if path == "/llms.txt":
        body = web_site.llms_txt_bytes()
        if body is None:
            return False
        _send_bytes(
            handler,
            body,
            content_type="text/plain; charset=utf-8",
            cache_control="public, max-age=3600",
        )
        return True
    if path.startswith("/site/"):
        rel = path[len("/site/") :]
        got = web_site.read_site_file(rel)
        if not got:
            handler.send_response(404)
            handler.end_headers()
            return True
        body, ctype = got
        if ctype.startswith("text/css"):
            body = web_site.apply_css_asset_versions(body, rel)
        # Versioned URLs (?v=mtime) make long cache safe; HTML/CSS rewrite on change.
        _send_bytes(handler, body, content_type=ctype, cache_control="public, max-age=86400")
        return True
    if path.startswith("/assets/"):
        rel = path[len("/assets/") :]
        got = web_site.read_assets_file(rel)
        if not got:
            handler.send_response(404)
            handler.end_headers()
            return True
        body, ctype = got
        _send_bytes(handler, body, content_type=ctype, cache_control="public, max-age=86400")
        return True
    return False


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _read_json_body(handler: BaseHTTPRequestHandler, max_bytes: int = 16_384) -> dict | None:
    length_raw = handler.headers.get("Content-Length") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        return None
    if length < 0 or length > max_bytes:
        return None
    try:
        raw = handler.rfile.read(length)
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _webapp_credentials(
    handler: BaseHTTPRequestHandler, body: dict | None = None
) -> tuple[str, str]:
    """Return (init_data, app_token) from headers / query / JSON body."""
    init_data = ""
    token = ""
    auth = handler.headers.get("Authorization") or ""
    if auth.lower().startswith("tma "):
        init_data = auth[4:].strip()
    elif auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    header_init = handler.headers.get("X-Telegram-Init-Data") or ""
    if header_init.strip():
        init_data = header_init.strip()
    header_token = handler.headers.get("X-Chat-Token") or ""
    if header_token.strip():
        token = header_token.strip()
    if body:
        if isinstance(body.get("init_data"), str) and body["init_data"].strip():
            init_data = body["init_data"].strip()
        if isinstance(body.get("token"), str) and body["token"].strip():
            token = body["token"].strip()
        if isinstance(body.get("t"), str) and body["t"].strip():
            token = body["t"].strip()
    query = parse_qs(urlparse(handler.path).query)
    if not init_data:
        init_data = (query.get("initData") or query.get("init_data") or [""])[0]
    if not token:
        token = (query.get("t") or query.get("token") or [""])[0]
    return init_data, token


def _handle_chat_webapp_get(handler: BaseHTTPRequestHandler) -> bool:
    """Serve Mini App static + GET APIs. Returns True if handled."""
    import chat_webapp

    path = handler._path_only()
    if path == "/app/chat":
        # Relative app.js/style.css break without a trailing slash.
        query = urlparse(handler.path).query.replace("\r", "").replace("\n", "")
        loc = "/app/chat/" + (f"?{query}" if query else "")
        handler.send_response(302)
        handler.send_header("Location", loc)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    if path == "/app/chat/":
        static = chat_webapp.static_file("index.html")
        if not static:
            handler.send_response(404)
            handler.end_headers()
            return True
        body, ctype = static
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    if path.startswith("/app/chat/") and path.count("/") == 3:
        name = path.rsplit("/", 1)[-1]
        static = chat_webapp.static_file(name)
        if static:
            body, ctype = static
            handler.send_response(200)
            handler.send_header("Content-Type", ctype)
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return True
    if path == "/app/chat/api/session":
        init_data, token = _webapp_credentials(handler)
        status, payload = chat_webapp.api_session(init_data=init_data, token=token)
        _json_response(handler, status, payload)
        return True
    if path == "/app/chat/api/online":
        init_data, token = _webapp_credentials(handler)
        status, payload = chat_webapp.api_online(init_data=init_data, token=token)
        _json_response(handler, status, payload)
        return True
    if path == "/app/chat/api/resolve":
        query = parse_qs(urlparse(handler.path).query)
        q = (query.get("q") or [""])[0]
        init_data, token = _webapp_credentials(handler)
        status, payload = chat_webapp.api_resolve(
            init_data=init_data, token=token, query=q
        )
        _json_response(handler, status, payload)
        return True
    if path == "/app/chat/api/oauth-url":
        init_data, token = _webapp_credentials(handler)
        status, payload = chat_webapp.api_oauth_url(init_data=init_data, token=token)
        _json_response(handler, status, payload)
        return True
    if path.startswith("/app/chat"):
        handler.send_response(404)
        handler.end_headers()
        return True
    return False


def _handle_chat_webapp_post(handler: BaseHTTPRequestHandler) -> bool:
    import chat_webapp

    path = handler._path_only()
    if path != "/app/chat/api/send":
        return False
    body = _read_json_body(handler)
    if body is None:
        _json_response(handler, 400, {"ok": False, "error": "bad_json"})
        return True
    init_data, token = _webapp_credentials(handler, body)
    status, payload = chat_webapp.api_send(
        init_data=init_data,
        token=token,
        broadcaster_login=str(body.get("broadcaster_login") or ""),
        message=str(body.get("message") or ""),
    )
    _json_response(handler, status, payload)
    return True


class _HealthHandler(BaseHTTPRequestHandler):
    timeout = 60  # half-open clients must not hold a worker forever
    _response_started = False
    # No "BaseHTTP/0.6 Python/x.y" fingerprint for webhook callers (incl. MAX)
    # or any other prober of the public origin.
    server_version = ""
    sys_version = ""

    def version_string(self) -> str:
        return "HTTP"

    def _path_only(self) -> str:
        return urlparse(self.path).path

    def _health_paths(self) -> bool:
        return self._path_only() == "/health"

    def send_response(self, code: int, message: str | None = None) -> None:
        self._response_started = True
        super().send_response(code, message)

    def _run_route(self, method: str, route: Callable[[], None]) -> None:
        """Log a crashing route and answer 500 instead of dropping the connection."""
        self._response_started = False
        try:
            route()
        except (BrokenPipeError, ConnectionResetError):
            # Client left mid-response; nothing for the operator to fix.
            return
        except Exception:
            logger.exception(
                "http request failed method=%s route=%s",
                method,
                self._path_only(),
            )
            if not self._response_started:
                _send_bytes(
                    self,
                    b"internal error",
                    content_type="text/plain",
                    status=500,
                )

    def do_GET(self) -> None:
        self._run_route("GET", self._get)

    def do_POST(self) -> None:
        self._run_route("POST", self._post)

    def _get(self) -> None:
        path = self._path_only()
        if _enforce_http_rate_limit(self, path):
            return
        if path == "/oauth/twitch/callback":
            query = parse_qs(urlparse(self.path).query)
            status, body, content_type = _handle_twitch_oauth(query)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/oauth/donationalerts/callback":
            query = parse_qs(urlparse(self.path).query)
            status, body, content_type = _handle_donationalerts_oauth(query)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/download/audio-watch-agent.zip":
            from audio_watch import build_agent_zip

            data = build_agent_zip()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header(
                "Content-Disposition",
                'attachment; filename="TwitchAudioWatch.zip"',
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return
        if path.startswith("/vod/p/"):
            if _try_serve_vod_proxy(self, path):
                return
        if _try_serve_clip_compilation(self, path):
            return
        if _try_serve_site_static(self, path):
            return
        if path.startswith("/app/chat"):
            if _handle_chat_webapp_get(self):
                return
        if path == "/app/premium-channel":
            lang = _request_lang(self)
            body = _premium_channel_tip_page(lang)
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=3600",
            )
            return
        if path == "/placeholders":
            lang = _request_lang(self)
            body = _placeholders_page(lang)
            _send_bytes(self, body, content_type="text/html; charset=utf-8")
            return
        if path == "/privacy":
            lang = _request_lang(self)
            body = _privacy_page(lang)
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=3600",
            )
            return
        if path == "/guide":
            lang = _request_lang(self)
            body = _guide_page(lang)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path == "/api/site/live-premium":
            body = _live_premium_json()
            _send_bytes(
                self,
                body,
                content_type="application/json; charset=utf-8",
                cache_control="public, max-age=30",
            )
            return
        if path == "/features":
            import web_site

            lang = _request_lang(self)
            body = web_site.features_page(lang)
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path == "/pricing":
            import web_site

            lang = _request_lang(self)
            body = web_site.pricing_page(lang)
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path == "/blog" or path.startswith("/blog/"):
            import web_site

            lang = _request_lang(self)
            # Blog hub + posts are RU-only for now (permanent → 301).
            if path == "/blog":
                if lang != "ru":
                    self.send_response(301)
                    self.send_header("Location", "/blog?lang=ru")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = web_site.blog_page("ru")
            else:
                slug = path[len("/blog/") :].strip("/")
                post = web_site.get_blog_post(slug)
                if post is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                # Location must use the trusted catalog slug, not the raw path
                # (response-splitting / header injection).
                if lang != "ru":
                    self.send_response(301)
                    self.send_header(
                        "Location", f"/blog/{post.slug}?lang=ru"
                    )
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = web_site.blog_post_page(post.slug)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path == "/webhook":
            lang = _request_lang(self)
            body = _webhook_docs_page(lang)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path == "/":
            import web_site

            # Apex marketing default is RU; ?lang= serves real localized HTML.
            query = parse_qs(urlparse(self.path).query)
            raw_lang = (query.get("lang") or [None])[0]
            body = web_site.landing_page(raw_lang or "ru")
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            _send_bytes(
                self,
                body,
                content_type="text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path.startswith("/health/c/"):
            name = path[len("/health/c/") :]
            if not name or "/" in name:
                self.send_response(404)
                self.end_headers()
                return
            status, body = evaluate_component_health(name)
            _send_bytes(self, body, content_type="text/plain", status=status)
            return
        if not self._health_paths():
            self.send_response(404)
            self.end_headers()
            return
        status, body = evaluate_health()
        _send_bytes(self, body, content_type="text/plain", status=status)

    def _post(self) -> None:
        path = self._path_only()
        if _enforce_http_rate_limit(self, path):
            return
        if path.startswith("/app/chat"):
            if _handle_chat_webapp_post(self):
                return
        if path == "/telegram/webhook":
            try:
                status, body = _handle_telegram_webhook_post(self)
            except Exception:
                logger.exception("telegram webhook handler failed")
                status, body = 500, b"error"
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/internal/persistence/handoff":
            status, body = _handle_persistence_handoff(self)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/internal/persistence/resume":
            status, body = _handle_persistence_resume(self)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/internal/persistence/flush":
            status, body = _handle_persistence_flush(self)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/hooks/audio-watch":
            try:
                status, body = _handle_audio_watch_post(self)
            except Exception:
                logger.exception("audio-watch webhook handler failed")
                status, body = 500, b'{"ok":false,"error":"error"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/hooks/posthog-issues":
            status, body = _handle_posthog_issue_post(self)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/hooks/hostkey-login":
            status, body = _handle_hostkey_login_post(self)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/hooks/eventsub":
            try:
                status, body, content_type = _handle_eventsub_post(self)
            except Exception:
                logger.exception("EventSub webhook handler failed")
                status, body, content_type = 500, b"error", "text/plain"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path == "/hooks/max/updates":
            try:
                status, body = _handle_max_updates_post(self)
            except Exception:
                logger.exception("Max updates webhook handler failed")
                status, body = 500, b"error"
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        if path.startswith("/hooks/max/d/"):
            try:
                status, body = _handle_max_ingest_post(self, path)
            except Exception:
                logger.exception("Max ingest webhook handler failed")
                status, body = 500, b"error"
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_HEAD(self) -> None:
        # Same routes as GET; _send_bytes omits the body for HEAD.
        self._run_route("HEAD", self._get)

    def log_message(self, format: str, *args) -> None:
        pass


def start_health_server() -> None:
    port = int(os.getenv("PORT", "8080"))
    # Threading so OAuth Twitch calls cannot block /health.
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever,
        daemon=True,
        name="health-server",
    )
    thread.start()
