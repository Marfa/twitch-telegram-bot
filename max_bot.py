"""Thin MAX Messenger bot: updates webhook + outbound-alert ingest.

Phase 3–4: DM + group/channel destinations, link codes, unlink, send via Max API.
Never log tokens, update secrets, or per-dest webhook secrets.

Isolation: this module never talks to MAX directly — every outbound call
goes through ``max_api`` (dedicated ``MAX_PROXY_URL`` egress, fail closed;
see its docstring), so MAX cannot learn the VPS IP from the bot. Inbound
updates arrive on the public Cloudflare-proxied origin. Handlers here only
touch ``max_*`` DB rows; no MAX input is fetched as a URL.
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from db.protocol import Database
from outbound_webhook import (
    DELIVERY_ID_HEADER,
    SIGNATURE_HEADER,
    generate_secret,
    verify_signature,
)
from token_crypto import encrypt_secret, try_decrypt_secret

import max_api

logger = logging.getLogger(__name__)

MAX_UPDATES_PATH = "/hooks/max/updates"
MAX_INGEST_PREFIX = "/hooks/max/d/"
LINK_CODE_TTL = timedelta(minutes=30)
_MSG_MIN_INTERVAL = 0.55  # ≤2 msg/s per peer
_BODY_MAX = 256_000
_PUBLIC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_CMD_RE = re.compile(r"^/([a-zA-Z_]+)(?:@\S+)?(?:\s+(.*))?$", re.DOTALL)
# token_hex(4)=8 chars; rare fallback token_hex(8)=16; allow 6–32 for resolve bounds
_LINK_CODE_TOKEN_RE = re.compile(r"\b([0-9A-Fa-f]{6,32})\b")

_UPDATE_TYPES = [
    "bot_started",
    "message_created",
    "message_callback",
    "bot_added",
    "bot_removed",
    "bot_admin_permissions_changed",
    "comment_created",
]

# Onboarding callback payloads (inline_keyboard type=callback).
_CB_MENU = "ob:menu"
_CB_HAVE = "ob:have"
_CB_NEW = "ob:new"
_CB_CODE = "ob:code"
_CB_LIST = "ob:list"
_CB_GROUP = "ob:group"

_db: Database | None = None
_throttle_lock = threading.Lock()
_last_send_at: dict[str, float] = {}
_channel_chat_id_cache: int | None = None
_comment_loop: Any = None
_comment_on_event: Any = None


def configure(db: Database) -> None:
    global _db
    _db = db


def register_comment_notify_bridge(loop: Any, on_event: Any) -> None:
    """Bridge Max ``comment_created`` → async Telegram admin notify (PTB loop)."""
    global _comment_loop, _comment_on_event
    _comment_loop = loop
    _comment_on_event = on_event


def _require_db() -> Database:
    if _db is None:
        raise RuntimeError("max_bot.configure(db) not called")
    return _db


def _is_dialog_suspended(exc: max_api.MaxApiError) -> bool:
    """MAX ``error.dialog.suspended`` — recipient stopped/blocked the bot."""
    return "dialog.suspended" in f"{exc.code or ''} {exc}"


def updates_callback_url() -> str:
    from config import MAX_WEBHOOK_URL, PUBLIC_BASE_URL

    # Dedicated relay/proxied host for MAX inbound, when configured: MAX
    # subscribes to (and connects to) only that host, not the main origin.
    override = (MAX_WEBHOOK_URL or "").strip().rstrip("/")
    if override.startswith("https://"):
        return override
    base = (PUBLIC_BASE_URL or "").rstrip("/")
    if not base:
        return ""
    return f"{base}{MAX_UPDATES_PATH}"


def ingest_url_for(public_id: str) -> str:
    from config import PUBLIC_BASE_URL

    base = (PUBLIC_BASE_URL or "").rstrip("/")
    pid = (public_id or "").strip()
    if not base or not pid:
        return ""
    return f"{base}{MAX_INGEST_PREFIX}{pid}"


def updates_secret() -> str:
    from config import MAX_UPDATES_SECRET

    return (MAX_UPDATES_SECRET or "").strip()


def _bot_commands_payload(*, lang: str = "ru") -> list[dict[str, str]]:
    """Slash hints for Max ``/`` menu (API has no per-locale list — use ``lang``)."""
    from i18n import t

    return [
        {"name": name, "description": t(desc_key, lang)[:128]}
        for name, desc_key in (
            ("start", "max_cmd_start_desc"),
            ("link", "max_cmd_link_desc"),
            ("list", "max_cmd_list_desc"),
            ("unlink", "max_cmd_unlink_desc"),
            ("help", "max_cmd_help_desc"),
        )
    ]


def ensure_max_bot_commands() -> bool:
    """Register Max slash commands so ``/`` shows the hint list. Returns True if ok."""
    from config import MAX_BOT_TOKEN

    if not (MAX_BOT_TOKEN or "").strip():
        return False
    if not max_api.egress_configured():
        return False
    try:
        max_api.set_my_commands(_bot_commands_payload(lang="ru"))
        logger.info("Max bot commands registered")
        return True
    except max_api.MaxApiError:
        logger.exception("Max set_my_commands failed")
        return False


def _static_max_proxy_configured() -> bool:
    from config import MAX_PROXY_URL

    return bool((MAX_PROXY_URL or "").strip())


def bootstrap_max_subscription(*, allow_autopick_probe: bool = True) -> bool:
    """Ensure Max delivers updates to our HTTPS endpoint. Returns True if ok/skipped.

    With ``allow_autopick_probe=False`` (bot startup) no proxy probing or
    MAX network I/O happens when egress would need the free-proxy
    autopick: probing can take a minute and must not stall startup /
    health readiness. The bootstrap then runs lazily via
    :func:`ensure_max_ready_for_send` right before the first alert send.
    A static ``MAX_PROXY_URL`` never needs probing, so startup bootstrap
    proceeds immediately in that case.
    """
    from config import MAX_BOT_TOKEN

    if not (MAX_BOT_TOKEN or "").strip():
        logger.info("MAX_BOT_TOKEN unset — skip Max subscription bootstrap")
        return False
    if not allow_autopick_probe and not _static_max_proxy_configured():
        if max_api.egress_configured():
            logger.info(
                "Max bootstrap deferred to first send "
                "(no proxy probing at startup)"
            )
        else:
            logger.warning(
                "No MAX egress (MAX_PROXY_URL / MAX_PROXY_AUTOPICK) — "
                "Max disabled (VPS IP not exposed to MAX)"
            )
        return False
    if not max_api.egress_configured():
        # Fail closed: no direct VPS → MAX connection, ever.
        logger.warning(
            "No MAX egress (MAX_PROXY_URL / MAX_PROXY_AUTOPICK) — "
            "Max disabled (VPS IP not exposed to MAX)"
        )
        return False
    # Slash menu is independent of webhook subscription — always refresh.
    ensure_max_bot_commands()
    secret = updates_secret()
    if not secret:
        logger.warning("MAX_UPDATES_SECRET unset — skip Max subscription bootstrap")
        return False
    url = updates_callback_url()
    if not url.startswith("https://"):
        logger.warning("PUBLIC_BASE_URL missing/invalid — skip Max subscription")
        return False
    try:
        existing = max_api.list_subscriptions()
    except max_api.MaxApiError:
        logger.exception("Max list_subscriptions failed")
        return False
    for sub in existing:
        sub_url = str(sub.get("url") or "").strip()
        if sub_url != url:
            continue
        types = sub.get("update_types")
        have = {str(t) for t in types} if isinstance(types, list) else set()
        if have and set(_UPDATE_TYPES).issubset(have):
            logger.info("Max subscription already registered")
            return True
        # Same URL but missing group events — replace.
        try:
            max_api.unsubscribe(url)
        except max_api.MaxApiError:
            logger.exception("Max unsubscribe before refresh failed")
            return False
        break
    try:
        max_api.subscribe(
            url,
            update_types=list(_UPDATE_TYPES),
            secret=secret,
        )
        logger.info("Max subscription registered")
        return True
    except max_api.MaxApiError:
        logger.exception("Max subscribe failed")
        return False


_max_ready_lock = threading.Lock()
_max_ready_done = False


def ensure_max_ready_for_send() -> bool:
    """Run the deferred MAX bootstrap once, right before an alert send.

    This is where free-proxy autopick probing belongs: at send time, not
    at bot startup. Idempotent; a failed attempt is retried on the next
    send (the bootstrap itself re-checks existing subscriptions).
    """
    global _max_ready_done
    if _max_ready_done:
        return True
    with _max_ready_lock:
        if _max_ready_done:
            return True
        if bootstrap_max_subscription():
            _max_ready_done = True
            return True
        return False


def _reset_max_ready_for_tests() -> None:
    global _max_ready_done
    with _max_ready_lock:
        _max_ready_done = False


def handle_updates_post(
    *,
    headers: Any,
    body: bytes,
) -> tuple[int, bytes]:
    """Process Max platform Update webhook. Always return quickly."""
    secret = updates_secret()
    if not secret:
        return 503, b"not configured"
    got = ""
    try:
        got = str(headers.get("X-Max-Bot-Api-Secret") or "").strip()
    except Exception:
        got = ""
    if not got or not hmac.compare_digest(
        got.encode("utf-8", "ignore"), secret.encode("utf-8")
    ):
        return 401, b"unauthorized"
    if len(body) > _BODY_MAX:
        return 413, b"payload too large"
    try:
        import json

        data = json.loads(body.decode("utf-8"))
    except Exception:
        return 400, b"bad json"
    if not isinstance(data, dict):
        return 400, b"bad json"
    try:
        _process_update(data)
    except max_api.MaxApiError as exc:
        if _is_dialog_suspended(exc):
            logger.info("Max update skipped: dialog suspended")
        else:
            logger.exception("Max update handler failed")
    except Exception:
        logger.exception("Max update handler failed")
    # Still 200 so Max does not retry forever on app bugs.
    return 200, b"ok"


def handle_ingest_post(
    public_id: str,
    *,
    headers: Any,
    body: bytes,
) -> tuple[int, bytes]:
    """Accept our outbound webhook contract and fan-out to Max DM/group/channel."""
    db = _require_db()
    pid = (public_id or "").strip()
    if not _PUBLIC_ID_RE.fullmatch(pid):
        return 404, b"not found"
    dest = db.get_max_destination_by_public_id(pid)
    if dest is None or not dest.enabled:
        return 404, b"not found"
    if dest.kind not in ("dm", "chat", "channel"):
        return 404, b"not found"
    plain_secret = try_decrypt_secret(dest.webhook_secret)
    if plain_secret is None or plain_secret == "":
        return 500, b"secret error"
    sig = ""
    try:
        sig = str(headers.get(SIGNATURE_HEADER) or "").strip()
    except Exception:
        sig = ""
    if not verify_signature(body, plain_secret, sig):
        return 401, b"bad signature"
    if len(body) > _BODY_MAX:
        return 413, b"payload too large"
    try:
        import json

        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return 400, b"bad json"
    if not isinstance(payload, dict):
        return 400, b"bad json"
    delivery_id = str(payload.get("delivery_id") or "").strip()
    if not delivery_id:
        try:
            delivery_id = str(headers.get(DELIVERY_ID_HEADER) or "").strip()
        except Exception:
            delivery_id = ""
    if not delivery_id:
        return 400, b"missing delivery_id"
    if db.has_max_delivery(delivery_id):
        return 200, b"ok"
    if not db.mark_max_delivery_seen(delivery_id, dest.id):
        return 200, b"ok"
    try:
        deliver_alert_to_destination(dest, payload)
    except max_api.MaxApiError as exc:
        if _is_dialog_suspended(exc):
            # Terminal: recipient stopped the bot — retrying is pointless.
            logger.info("Max alert dropped: dialog suspended dest=%s", dest.id)
            return 200, b"ok"
        db.unmark_max_delivery_seen(delivery_id, dest.id)
        logger.warning("Max send failed status=%s", exc.status_code)
        if exc.status_code in (401, 403, 404, 410):
            return 502, b"send failed"
        if exc.status_code == 429:
            return 429, b"rate limited"
        return 502, b"send failed"
    except Exception:
        db.unmark_max_delivery_seen(delivery_id, dest.id)
        logger.exception("Max alert deliver failed")
        return 500, b"error"
    return 200, b"ok"


def _process_update(data: dict[str, Any]) -> None:
    update_type = str(data.get("update_type") or "").strip()
    if update_type == "bot_started":
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        locale = str(data.get("user_locale") or "").strip()
        _onboard_user(user, locale=locale)
        return
    if update_type == "message_callback":
        _on_message_callback(data)
        return
    if update_type == "bot_added":
        _on_bot_added(data)
        return
    if update_type == "bot_removed":
        _on_bot_removed(data)
        return
    if update_type == "bot_admin_permissions_changed":
        _on_permissions_changed(data)
        return
    if update_type == "message_created":
        _on_message_created(data)
        return
    if update_type == "comment_created":
        _on_comment_created(data)
        return


def _on_bot_added(data: dict[str, Any]) -> None:
    try:
        chat_id = int(data.get("chat_id") or 0)
    except (TypeError, ValueError):
        chat_id = 0
    if chat_id == 0:
        return
    is_channel = bool(data.get("is_channel"))
    if is_channel:
        _maybe_cache_official_channel(chat_id)
    try:
        membership = max_api.get_chat_membership(chat_id)
    except max_api.MaxApiError as exc:
        logger.warning("Max members/me on bot_added failed status=%s", exc.status_code)
        membership = None
    if not max_api.bot_can_post(membership, is_channel=is_channel):
        logger.info("Max bot cannot post in chat_id=%s channel=%s", chat_id, is_channel)
        return
    text = (
        "Бот добавлен. Чтобы привязать оповещения из Telegram, напишите сюда /link\n"
        "(нужны права писать сообщения)."
        if not is_channel
        else "Бот добавлен в канал. Админ с правом писать посты: /link — код для Telegram."
    )
    try:
        _throttled_send(chat_id=chat_id, text=text)
    except max_api.MaxApiError as exc:
        logger.warning("Max bot_added welcome failed status=%s", exc.status_code)


def _on_bot_removed(data: dict[str, Any]) -> None:
    db = _require_db()
    try:
        chat_id = int(data.get("chat_id") or 0)
    except (TypeError, ValueError):
        chat_id = 0
    if chat_id == 0:
        return
    dest = db.get_max_destination_by_chat_id(chat_id)
    if dest is not None and dest.enabled:
        db.set_max_destination_enabled(dest.id, False)
        logger.info("Max dest disabled after bot_removed chat_id=%s", chat_id)


def _on_permissions_changed(data: dict[str, Any]) -> None:
    try:
        chat_id = int(data.get("chat_id") or 0)
    except (TypeError, ValueError):
        chat_id = 0
    if chat_id == 0:
        return
    is_channel = bool(data.get("is_channel"))
    db = _require_db()
    dest = db.get_max_destination_by_chat_id(chat_id)
    if dest is None:
        return
    try:
        membership = max_api.get_chat_membership(chat_id)
    except max_api.MaxApiError:
        return
    if not max_api.bot_can_post(membership, is_channel=is_channel):
        if dest.enabled:
            db.set_max_destination_enabled(dest.id, False)
            logger.info("Max dest paused — no write permission chat_id=%s", chat_id)


def _on_message_created(data: dict[str, Any]) -> None:
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    sender = message.get("sender") if isinstance(message.get("sender"), dict) else {}
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    recipient = (
        message.get("recipient") if isinstance(message.get("recipient"), dict) else {}
    )
    text = str(body.get("text") or "").strip()
    if not text:
        return
    chat_type = str(recipient.get("chat_type") or "").strip().lower()
    try:
        chat_id = int(recipient.get("chat_id") or 0)
    except (TypeError, ValueError):
        chat_id = 0
    locale = str(data.get("user_locale") or "").strip()

    if chat_type in ("", "dialog") or chat_id == 0:
        # DM with the bot
        if text.lower().startswith("/start"):
            _onboard_user(sender, locale=locale)
            return
        _handle_dm_command(sender, text, locale=locale)
        return

    # Group / channel
    cmd, arg = _parse_command(text)
    if cmd == "help":
        lang = _normalize_lang(locale)
        try:
            uid = int(sender.get("user_id") or 0)
        except (TypeError, ValueError):
            uid = 0
        text, attachments = _help_screen(lang, user_id=uid)
        _throttled_send(chat_id=chat_id, text=text, attachments=attachments)
        return
    if cmd in ("link", "start"):
        _link_chat_destination(
            sender,
            chat_id=chat_id,
            is_channel=(chat_type == "channel"),
            locale=locale,
        )
        return
    if cmd == "unlink":
        _unlink_chat_destination(sender, chat_id=chat_id, locale=locale)
        return


def _parse_command(text: str) -> tuple[str | None, str]:
    m = _CMD_RE.match((text or "").strip())
    if not m:
        return None, ""
    return (m.group(1) or "").lower(), (m.group(2) or "").strip()


def _onboard_user(user: dict[str, Any], *, locale: str = "") -> None:
    """/start and bot_started: choice menu — no link code until the user picks a path."""
    db = _require_db()
    try:
        max_user_id = int(user.get("user_id") or 0)
    except (TypeError, ValueError):
        max_user_id = 0
    if max_user_id <= 0:
        return
    username = str(user.get("username") or "").strip()
    lang = _normalize_lang(locale)
    db.upsert_max_user(max_user_id, username=username, lang=lang)
    text, attachments = _menu_start(lang)
    _throttled_send(user_id=max_user_id, text=text, attachments=attachments)


def _on_message_callback(data: dict[str, Any]) -> None:
    cb = data.get("callback") if isinstance(data.get("callback"), dict) else {}
    callback_id = str(cb.get("callback_id") or "").strip()
    payload = str(cb.get("payload") or "").strip()
    user = cb.get("user") if isinstance(cb.get("user"), dict) else {}
    locale = str(data.get("user_locale") or "").strip()
    try:
        max_user_id = int(user.get("user_id") or 0)
    except (TypeError, ValueError):
        max_user_id = 0
    if max_user_id <= 0 or not callback_id:
        return
    db = _require_db()
    lang = _normalize_lang(locale)
    db.upsert_max_user(
        max_user_id,
        username=str(user.get("username") or "").strip(),
        lang=lang,
    )
    text, attachments = _screen_for_payload(db, max_user_id, payload, lang=lang)
    _answer_callback(
        callback_id,
        text=text,
        attachments=attachments,
        user_id=max_user_id,
    )


def _screen_for_payload(
    db: Database,
    max_user_id: int,
    payload: str,
    *,
    lang: str,
) -> tuple[str, list[dict[str, Any]]]:
    if payload == _CB_NEW:
        return _menu_new(lang)
    if payload == _CB_GROUP:
        return _menu_group(lang)
    if payload == _CB_LIST:
        dests = db.list_max_destinations(max_user_id)
        return _menu_list(lang, dests)
    if payload in (_CB_HAVE, _CB_CODE):
        dest, _, _ = _ensure_dm_destination(db, max_user_id)
        code = _issue_link_code(db, max_user_id=max_user_id, dest_id=dest.id)
        return _menu_have(lang, code=code)
    # Default / unknown → start menu
    return _menu_start(lang)


def _answer_callback(
    callback_id: str,
    *,
    text: str,
    attachments: list[dict[str, Any]] | None,
    user_id: int,
) -> None:
    message: dict[str, Any] = {"text": text}
    if attachments is not None:
        message["attachments"] = attachments
    try:
        max_api.answer_callback(callback_id, message=message)
        return
    except max_api.MaxApiError as exc:
        logger.warning(
            "Max answer_callback failed status=%s — fallback send",
            exc.status_code,
        )
    try:
        _throttled_send(
            user_id=user_id,
            text=text,
            attachments=attachments,
        )
    except max_api.MaxApiError as exc:
        logger.warning("Max onboard fallback send failed status=%s", exc.status_code)


def _handle_dm_command(
    user: dict[str, Any], text: str, *, locale: str = ""
) -> None:
    db = _require_db()
    try:
        max_user_id = int(user.get("user_id") or 0)
    except (TypeError, ValueError):
        max_user_id = 0
    if max_user_id <= 0:
        return
    lang = _normalize_lang(locale)
    db.upsert_max_user(
        max_user_id,
        username=str(user.get("username") or "").strip(),
        lang=lang,
    )
    cmd, arg = _parse_command(text)
    if cmd in ("link", "code"):
        dest, _, _ = _ensure_dm_destination(db, max_user_id)
        code = _issue_link_code(db, max_user_id=max_user_id, dest_id=dest.id)
        _throttled_send(
            user_id=max_user_id,
            text=_dm_code_text(lang=lang, code=code, kind="dm"),
        )
        return
    if cmd in ("list", "destinations", "dests"):
        dests = db.list_max_destinations(max_user_id)
        _throttled_send(
            user_id=max_user_id,
            text=_list_dests_text(lang=lang, dests=dests),
        )
        return
    if cmd == "unlink":
        _unlink_from_dm(max_user_id, arg, lang=lang)
        return
    if cmd == "help":
        text, attachments = _help_screen(lang, user_id=max_user_id)
        _throttled_send(
            user_id=max_user_id, text=text, attachments=attachments
        )
        return


def _link_chat_destination(
    user: dict[str, Any],
    *,
    chat_id: int,
    is_channel: bool,
    locale: str = "",
) -> None:
    db = _require_db()
    try:
        max_user_id = int(user.get("user_id") or 0)
    except (TypeError, ValueError):
        max_user_id = 0
    if max_user_id <= 0 or chat_id == 0:
        return
    lang = _normalize_lang(locale)
    db.upsert_max_user(
        max_user_id,
        username=str(user.get("username") or "").strip(),
        lang=lang,
    )
    try:
        membership = max_api.get_chat_membership(chat_id)
    except max_api.MaxApiError as exc:
        _throttled_send(
            chat_id=chat_id,
            text=_err_membership(lang, status=exc.status_code),
        )
        return
    if not max_api.bot_can_post(membership, is_channel=is_channel):
        _throttled_send(chat_id=chat_id, text=_err_no_write(lang))
        return
    kind = "channel" if is_channel else "chat"
    dest = _ensure_chat_destination(
        db, max_user_id=max_user_id, chat_id=chat_id, kind=kind
    )
    if is_channel:
        # Capture official channel numeric id whenever admins /link there.
        _maybe_cache_official_channel(int(chat_id))
    code = _issue_link_code(db, max_user_id=max_user_id, dest_id=dest.id)
    msg = _dm_code_text(lang=lang, code=code, kind=kind)
    _throttled_send(chat_id=chat_id, text=msg)
    try:
        _throttled_send(user_id=max_user_id, text=msg)
    except max_api.MaxApiError:
        pass


def _unlink_chat_destination(
    user: dict[str, Any], *, chat_id: int, locale: str = ""
) -> None:
    db = _require_db()
    lang = _normalize_lang(locale)
    dest = db.get_max_destination_by_chat_id(chat_id)
    if dest is None or not dest.enabled:
        _throttled_send(chat_id=chat_id, text=_already_unlinked(lang))
        return
    try:
        max_user_id = int(user.get("user_id") or 0)
    except (TypeError, ValueError):
        max_user_id = 0
    # Only the linker (or anyone in chat) may unlink this chat dest.
    if max_user_id and dest.max_user_id and max_user_id != dest.max_user_id:
        # Still allow — chat admin asked to stop alerts in this room.
        pass
    db.set_max_destination_enabled(dest.id, False)
    _throttled_send(chat_id=chat_id, text=_unlinked_ok(lang, dest.public_id))


def _unlink_from_dm(max_user_id: int, arg: str, *, lang: str) -> None:
    db = _require_db()
    dests = db.list_max_destinations(max_user_id, enabled_only=True)
    if not dests:
        _throttled_send(user_id=max_user_id, text=_no_dests(lang))
        return
    target = None
    token = (arg or "").strip()
    if token.isdigit():
        idx = int(token) - 1
        if 0 <= idx < len(dests):
            target = dests[idx]
    elif token:
        upper = token.upper()
        for d in dests:
            if d.public_id == token or d.public_id.upper() == upper:
                target = d
                break
            if d.chat_id is not None and str(d.chat_id) == token:
                target = d
                break
    if target is None:
        _throttled_send(
            user_id=max_user_id,
            text=_list_dests_text(lang=lang, dests=dests)
            + "\n\n"
            + _unlink_usage(lang),
        )
        return
    db.set_max_destination_enabled(target.id, False)
    _throttled_send(
        user_id=max_user_id, text=_unlinked_ok(lang, target.public_id)
    )


def _ensure_dm_destination(
    db: Database, max_user_id: int
) -> tuple[Any, str, bool]:
    existing = db.get_max_dm_destination(max_user_id)
    if existing is not None:
        plain = try_decrypt_secret(existing.webhook_secret) or ""
        if not existing.enabled:
            db.set_max_destination_enabled(existing.id, True)
            existing = db.get_max_destination_by_id(existing.id) or existing
        return existing, plain, False
    public_id = secrets.token_urlsafe(18)
    plain = generate_secret()
    stored = encrypt_secret(plain)
    dest = db.create_max_destination(
        max_user_id,
        kind="dm",
        chat_id=None,
        public_id=public_id,
        webhook_secret=stored,
        enabled=True,
    )
    return dest, plain, True


def _ensure_chat_destination(
    db: Database,
    *,
    max_user_id: int,
    chat_id: int,
    kind: str,
) -> Any:
    existing = db.get_max_destination_by_chat_id(chat_id)
    if existing is not None:
        if not existing.enabled:
            db.set_max_destination_enabled(existing.id, True)
            existing = db.get_max_destination_by_id(existing.id) or existing
        return existing
    # Reuse DM secret style — each dest has its own ingest secret.
    public_id = secrets.token_urlsafe(18)
    plain = generate_secret()
    stored = encrypt_secret(plain)
    return db.create_max_destination(
        max_user_id,
        kind=kind if kind in ("chat", "channel") else "chat",
        chat_id=int(chat_id),
        public_id=public_id,
        webhook_secret=stored,
        enabled=True,
    )


def _issue_link_code(db: Database, *, max_user_id: int, dest_id: int) -> str:
    expires = (datetime.now(timezone.utc) + LINK_CODE_TTL).isoformat()
    for _ in range(8):
        code = secrets.token_hex(4).upper()
        try:
            db.create_max_link_code(
                code=code,
                max_user_id=max_user_id,
                dest_id=dest_id,
                expires_at=expires,
            )
            return code
        except Exception:
            continue
    code = secrets.token_hex(8).upper()
    db.create_max_link_code(
        code=code,
        max_user_id=max_user_id,
        dest_id=dest_id,
        expires_at=expires,
    )
    return code


def _tg_bot_link() -> str:
    from config import TELEGRAM_BOT_USERNAME

    name = (TELEGRAM_BOT_USERNAME or "twitchbot_game").lstrip("@")
    return f"https://t.me/{name}"


def _kb(*rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "inline_keyboard", "payload": {"buttons": list(rows)}}]


def _btn_cb(text: str, payload: str) -> dict[str, Any]:
    return {"type": "callback", "text": text[:64], "payload": payload}


def _btn_link(text: str, url: str) -> dict[str, Any]:
    return {"type": "link", "text": text[:64], "url": url}


_DEV_TG_URL = "https://t.me/immarfa"
_CHAT_TG_URL = "https://t.me/themarfa_gaming"


def _max_channel_url() -> str:
    from config import MAX_CHANNEL_LINK

    slug = (MAX_CHANNEL_LINK or "channel_twitchbot").strip().lstrip("@") or "channel_twitchbot"
    return f"https://max.ru/{slug}"


def _max_channel_button_label() -> str:
    from config import MAX_CHANNEL_LINK

    slug = (MAX_CHANNEL_LINK or "channel_twitchbot").strip().lstrip("@") or "channel_twitchbot"
    return f"Канал в MAX · {slug}"[:64]


def _welcome_community_line() -> str:
    """RU middle line for Max welcome (official Max channel + Twitch + support)."""
    return (
        f"Канал в MAX {_max_channel_url()} | "
        "Twitch https://www.twitch.tv/marfapr | Поддержка @immarfa"
    )


def _menu_start(_lang: str = "ru") -> tuple[str, list[dict[str, Any]]]:
    # Max UI is RU-only (audience in Russia).
    line = _welcome_community_line()
    text = (
        "Оповещения о стримах Twitch → MAX.\n"
        "Настройка — в Telegram; этот бот только доставляет сюда.\n\n"
        f"{line}\n\n"
        "Выберите, что вам подходит:"
    )
    rows = [
        [_btn_link(_max_channel_button_label(), _max_channel_url())],
        [_btn_cb("Есть настроенное оповещение", _CB_HAVE)],
        [_btn_cb("Создать оповещение", _CB_NEW)],
    ]
    return text, _kb(*rows)


def _menu_have(lang: str, *, code: str) -> tuple[str, list[dict[str, Any]]]:
    mins = int(LINK_CODE_TTL.total_seconds() // 60)
    en = lang.startswith("en")
    if en:
        text = (
            "You already set up alerts in Telegram — bind Max as the destination.\n\n"
            "1. In Telegram open the alert → Where to send → «To Max».\n"
            "2. Paste this DM link code:\n"
            f"{code}\n"
            f"Valid ~{mins} minutes.\n\n"
            "Group/channel: add this bot there and send /link — you get a code for that chat.\n"
            "Manage: /list · /unlink N"
        )
        rows = [
            [_btn_cb("New DM code", _CB_CODE)],
            [_btn_cb("Group / channel", _CB_GROUP)],
            [_btn_cb("My destinations", _CB_LIST)],
            [_btn_cb("« Back", _CB_MENU)],
        ]
    else:
        text = (
            "Оповещение уже есть в Telegram — привяжем Max как место доставки.\n\n"
            "1. В Telegram откройте оповещение → «Куда отправлять» → «В Max».\n"
            "2. Вставьте этот код связи (ЛС):\n"
            f"{code}\n"
            f"Действует ~{mins} мин.\n\n"
            "Группа/канал: добавьте бота туда и напишите /link — код для того чата.\n"
            "Управление: /list · /unlink N"
        )
        rows = [
            [_btn_cb("Новый код для ЛС", _CB_CODE)],
            [_btn_cb("Группа / канал", _CB_GROUP)],
            [_btn_cb("Мои назначения", _CB_LIST)],
            [_btn_cb("« Назад", _CB_MENU)],
        ]
    return text, _kb(*rows)


def _menu_new(lang: str) -> tuple[str, list[dict[str, Any]]]:
    tg = _tg_bot_link()
    en = lang.startswith("en")
    if en:
        text = (
            "New here — create the alert in Telegram first.\n\n"
            "1. Open the Telegram bot and tap Start / New.\n"
            "2. Choose the streamer and options.\n"
            "3. When asked where to send, pick «To Max» "
            "(or come back here for a link code).\n"
            "4. Return to Max and tap «I already have an alert».\n\n"
            f"Telegram bot: {tg}"
        )
        rows = [
            [_btn_link("Open Telegram bot", tg)],
            [_btn_cb("I already set it up", _CB_HAVE)],
            [_btn_cb("« Back", _CB_MENU)],
        ]
    else:
        text = (
            "Вы новый пользователь — сначала создайте оповещение в Telegram.\n\n"
            "1. Откройте Telegram-бота и нажмите «Старт» / «Новое».\n"
            "2. Выберите стримера и параметры.\n"
            "3. Когда спросит куда слать — «В Max» "
            "(или вернитесь сюда за кодом связи).\n"
            "4. Вернитесь в Max и нажмите «Есть настроенное оповещение».\n\n"
            f"Telegram-бот: {tg}"
        )
        rows = [
            [_btn_link("Открыть Telegram-бота", tg)],
            [_btn_cb("Уже настроил — взять код", _CB_HAVE)],
            [_btn_cb("« Назад", _CB_MENU)],
        ]
    return text, _kb(*rows)


def _menu_group(lang: str) -> tuple[str, list[dict[str, Any]]]:
    en = lang.startswith("en")
    if en:
        text = (
            "Deliver to a Max group or channel:\n\n"
            "1. Add this bot to the group/channel "
            "(channel: grant post permission).\n"
            "2. In that chat send /link — you get a link code.\n"
            "3. In Telegram: alert → Where to send → «To Max» → paste the code.\n\n"
            "DM code is only for private delivery; group/channel need /link there."
        )
        rows = [
            [_btn_cb("DM code instead", _CB_HAVE)],
            [_btn_cb("« Back", _CB_MENU)],
        ]
    else:
        text = (
            "Доставка в группу или канал Max:\n\n"
            "1. Добавьте этого бота в группу/канал "
            "(в канале — право писать посты).\n"
            "2. В том чате напишите /link — получите код связи.\n"
            "3. В Telegram: оповещение → «Куда отправлять» → «В Max» → вставьте код.\n\n"
            "Код из ЛС — только для лички; для группы/канала нужен /link там."
        )
        rows = [
            [_btn_cb("Код для ЛС", _CB_HAVE)],
            [_btn_cb("« Назад", _CB_MENU)],
        ]
    return text, _kb(*rows)


def _menu_list(
    lang: str, dests: list[Any]
) -> tuple[str, list[dict[str, Any]]]:
    body = _list_dests_text(lang=lang, dests=dests)
    en = lang.startswith("en")
    rows = [
        [_btn_cb("New DM code", _CB_CODE) if en else _btn_cb("Новый код для ЛС", _CB_CODE)],
        [_btn_cb("« Back", _CB_MENU) if en else _btn_cb("« Назад", _CB_MENU)],
    ]
    return body, _kb(*rows)


def _dm_code_text(*, lang: str, code: str, kind: str) -> str:
    label = {
        "dm": "ЛС" if not lang.startswith("en") else "DM",
        "chat": "группа" if not lang.startswith("en") else "group",
        "channel": "канал" if not lang.startswith("en") else "channel",
    }.get(kind, kind)
    if lang.startswith("en"):
        return (
            f"Link code ({label}) for Telegram → «To Max»:\n"
            f"{code}\n"
            f"Valid ~{int(LINK_CODE_TTL.total_seconds() // 60)} minutes."
        )
    return (
        f"Код связи ({label}) для Telegram → «В Max»:\n"
        f"{code}\n"
        f"Действует ~{int(LINK_CODE_TTL.total_seconds() // 60)} мин."
    )


def _list_dests_text(*, lang: str, dests: list[Any]) -> str:
    if not dests:
        return _no_dests(lang)
    lines = [
        "Your Max destinations:" if lang.startswith("en") else "Ваши назначения Max:"
    ]
    for i, d in enumerate(dests, start=1):
        mark = "" if d.enabled else (" [off]" if lang.startswith("en") else " [выкл]")
        peer = (
            f"user:{d.max_user_id}"
            if d.kind == "dm"
            else f"chat:{d.chat_id}"
        )
        lines.append(f"{i}. {d.kind} {peer} id={d.public_id}{mark}")
    return "\n".join(lines)


def _help_screen(
    _lang: str = "ru", *, user_id: int = 0
) -> tuple[str, list[dict[str, Any]] | None]:
    """Same content as Telegram «❓ Помощь» / ``/feedback`` / ``/help`` (RU-only)."""
    from i18n import btn, guide_url, t
    from translate import telegram_html_to_plain

    lang = "ru"
    text = telegram_html_to_plain(
        t("feedback", lang, user_id=int(user_id) if user_id else 0)
    ).strip()
    rows: list[list[dict[str, Any]]] = [
        [_btn_link("@immarfa", _DEV_TG_URL)],
        [_btn_link("@themarfa_gaming", _CHAT_TG_URL)],
    ]
    guide = guide_url(lang)
    if guide:
        rows.append([_btn_link(btn("guide", lang), guide)])
    return text, _kb(*rows)


def _no_dests(lang: str) -> str:
    return (
        "No destinations yet. /start or /link"
        if lang.startswith("en")
        else "Пока нет назначений. /start или /link"
    )


def _unlink_usage(lang: str) -> str:
    return (
        "Usage: /unlink 1  or  /unlink <public_id>"
        if lang.startswith("en")
        else "Формат: /unlink 1  или  /unlink <public_id>"
    )


def _unlinked_ok(lang: str, public_id: str) -> str:
    if lang.startswith("en"):
        return f"Destination disabled: {public_id}"
    return f"Назначение отключено: {public_id}"


def _already_unlinked(lang: str) -> str:
    return (
        "Nothing to unlink here."
        if lang.startswith("en")
        else "Здесь нечего отвязывать."
    )


def _err_membership(lang: str, *, status: int | None) -> str:
    if lang.startswith("en"):
        return f"Cannot read bot membership (HTTP {status})."
    return f"Не удалось проверить права бота (HTTP {status})."


def _err_no_write(lang: str) -> str:
    if lang.startswith("en"):
        return "Bot cannot post here. Grant write permission, then /link again."
    return "Бот не может писать сюда. Выдайте право писать и снова /link."


def _normalize_lang(_locale: str = "") -> str:
    """Max UI is Russian-only (users in Russia)."""
    return "ru"


def _official_channel_slug() -> str:
    from config import MAX_CHANNEL_LINK

    return (MAX_CHANNEL_LINK or "channel_twitchbot").strip().lstrip("@") or "channel_twitchbot"


def remember_official_channel_chat_id(chat_id: int, *, link: str = "") -> None:
    """Persist numeric official Max channel id (env-less SoR after first discovery)."""
    global _channel_chat_id_cache
    cid = int(chat_id or 0)
    if cid == 0:
        return
    _channel_chat_id_cache = cid
    db = _db
    if db is None:
        return
    try:
        slug = (link or "").strip() or _official_channel_slug()
        db.set_max_official_channel_chat_id(cid, link=slug)
    except Exception:
        logger.exception("persist Max official channel chat_id failed")


def _maybe_cache_official_channel(chat_id: int) -> None:
    """If ``chat_id`` is the configured Max channel, remember it for posts/comments."""
    global _channel_chat_id_cache
    if chat_id == 0:
        return
    from config import MAX_CHANNEL_CHAT_ID

    if MAX_CHANNEL_CHAT_ID and int(MAX_CHANNEL_CHAT_ID) == int(chat_id):
        remember_official_channel_chat_id(int(chat_id))
        return
    try:
        info = max_api.get_chat(int(chat_id))
    except max_api.MaxApiError:
        return
    link = str(info.get("link") or "").strip().rstrip("/")
    slug = link.rsplit("/", 1)[-1].lstrip("@").lower() if link else ""
    if slug == _official_channel_slug().lower():
        remember_official_channel_chat_id(int(chat_id), link=slug)
        logger.info("Max official channel chat_id cached chat_id=%s", chat_id)


def resolve_official_channel_chat_id() -> int:
    """chat_id of the official Max channel (env → memory → DB).

    Max ``GET /chats/{link}`` is broken (404); never resolve by public slug.
    """
    global _channel_chat_id_cache
    from config import MAX_CHANNEL_CHAT_ID

    if MAX_CHANNEL_CHAT_ID:
        cid = int(MAX_CHANNEL_CHAT_ID)
        _channel_chat_id_cache = cid
        return cid
    if _channel_chat_id_cache:
        return int(_channel_chat_id_cache)
    db = _db
    if db is not None:
        try:
            stored = db.get_max_official_channel_chat_id()
        except Exception:
            stored = None
            logger.exception("load Max official channel chat_id failed")
        if stored:
            _channel_chat_id_cache = int(stored)
            return int(stored)
    raise max_api.MaxApiError(
        "official Max channel chat_id unknown — set MAX_CHANNEL_CHAT_ID "
        "or send /link in the channel once",
        code="channel_not_found",
    )


def is_official_channel_chat_id(chat_id: int) -> bool:
    global _channel_chat_id_cache
    if chat_id == 0:
        return False
    from config import MAX_CHANNEL_CHAT_ID

    if MAX_CHANNEL_CHAT_ID and int(chat_id) == int(MAX_CHANNEL_CHAT_ID):
        return True
    if _channel_chat_id_cache and int(chat_id) == int(_channel_chat_id_cache):
        return True
    db = _db
    if db is not None:
        try:
            stored = db.get_max_official_channel_chat_id()
        except Exception:
            stored = None
        if stored and int(chat_id) == int(stored):
            _channel_chat_id_cache = int(stored)
            return True
    try:
        info = max_api.get_chat(int(chat_id))
    except max_api.MaxApiError:
        return False
    link = str(info.get("link") or "").strip().rstrip("/")
    slug = link.rsplit("/", 1)[-1].lstrip("@").lower() if link else ""
    if slug == _official_channel_slug().lower():
        remember_official_channel_chat_id(int(chat_id), link=slug)
        return True
    return False


def send_to_official_channel(
    text: str,
    *,
    pin: bool = False,
    pin_notify: bool = False,
    text_format: str | None = None,
) -> dict[str, Any]:
    """POST a post to the official Max channel. Raises MaxApiError.

    ``text_format`` is MAX markup (``html`` / ``markdown``). ``pin=True`` adds
    the new post to Max multipins (does not clear prior pins). Pin failure
    after a successful send is logged and does not raise.
    """
    ensure_max_ready_for_send()
    body = (text or "").strip()
    if not body:
        raise max_api.MaxApiError("empty channel post", code="proto.payload")
    chat_id = resolve_official_channel_chat_id()
    fallback = body
    if (text_format or "").strip().lower() == "html":
        from translate import telegram_html_to_plain

        fallback = telegram_html_to_plain(body)
    elif (text_format or "").strip().lower() == "markdown":
        fallback = _markdown_to_plain(body)
    fitted, fmt = _limit_max_text(body, text_format, fallback_plain=fallback)
    result = _throttled_send(chat_id=chat_id, text=fitted, text_format=fmt)
    if pin:
        mid = max_api.message_mid(result)
        if not mid:
            logger.warning(
                "Max channel post sent but mid missing — skip pin chat_id=%s",
                chat_id,
            )
            return result
        try:
            max_api.pin_message(chat_id, mid, notify=pin_notify)
        except max_api.MaxApiError as exc:
            logger.warning(
                "Max channel pin failed chat_id=%s mid=%s status=%s code=%s",
                chat_id,
                mid,
                exc.status_code,
                exc.code,
            )
        except Exception:
            logger.exception(
                "Max channel pin failed chat_id=%s mid=%s", chat_id, mid
            )
    return result


def fetch_official_channel_subscribers() -> int | None:
    """Official Max channel ``participants_count``, or None if Max API unavailable."""
    try:
        ensure_max_ready_for_send()
        chat_id = resolve_official_channel_chat_id()
        info = max_api.get_chat(chat_id)
        return int(info.get("participants_count") or 0)
    except max_api.MaxApiError as exc:
        logger.warning(
            "Max channel subscribers unavailable status=%s code=%s",
            exc.status_code,
            exc.code,
        )
        return None
    except Exception:
        logger.exception("Max channel subscribers fetch failed")
        return None


def _on_comment_created(data: dict[str, Any]) -> None:
    """Notify Telegram admins about new comments on the official Max channel."""
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    sender = message.get("sender") if isinstance(message.get("sender"), dict) else {}
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    recipient = (
        message.get("recipient") if isinstance(message.get("recipient"), dict) else {}
    )
    try:
        chat_id = int(recipient.get("chat_id") or 0)
    except (TypeError, ValueError):
        chat_id = 0
    if chat_id == 0 or not is_official_channel_chat_id(chat_id):
        return
    if sender.get("is_bot"):
        return
    text = str(body.get("text") or "").strip()
    if not text:
        return
    try:
        user_id = int(sender.get("user_id") or 0)
    except (TypeError, ValueError):
        user_id = 0
    username = str(sender.get("username") or "").strip()
    name = " ".join(
        p
        for p in (
            str(sender.get("first_name") or "").strip(),
            str(sender.get("last_name") or "").strip(),
        )
        if p
    ).strip()
    post_id = str(recipient.get("post_id") or "").strip()
    mid = ""
    msg_body = body
    if isinstance(msg_body, dict):
        mid = str(msg_body.get("mid") or "").strip()
    payload = {
        "chat_id": str(chat_id),
        "user_id": str(user_id) if user_id else "",
        "username": username,
        "name": name,
        "text": text[:2000],
        "post_id": post_id,
        "comment_mid": mid,
        "channel_url": _max_channel_url(),
    }
    _schedule_comment_notify(payload)


def _schedule_comment_notify(payload: dict[str, str]) -> None:
    import asyncio

    if _comment_loop is None or _comment_on_event is None:
        logger.warning("Max comment notify with no bridge registered")
        return
    fut = asyncio.run_coroutine_threadsafe(
        _comment_on_event(payload),
        _comment_loop,
    )

    def _done(f: Any) -> None:
        try:
            f.result()
        except Exception:
            logger.exception("Max comment admin notify failed")

    fut.add_done_callback(_done)


def peer_ids_for_destination(dest: Any) -> tuple[int | None, int | None]:
    """Return (user_id, chat_id) for Max send_message — exactly one set."""
    kind = str(getattr(dest, "kind", "") or "dm")
    if kind == "dm":
        return int(dest.max_user_id), None
    cid = getattr(dest, "chat_id", None)
    if cid is None:
        return None, None
    return None, int(cid)


def deliver_alert_to_destination(dest: Any, payload: dict[str, Any]) -> bool:
    """Send alert to Max dest. Returns True if image was dropped after upload fail."""
    text, text_format = _payload_to_max_formatted(payload)
    attachments = _payload_attachments(payload)
    user_id, chat_id = peer_ids_for_destination(dest)
    return _send_alert_with_image_fallback(
        user_id=user_id,
        chat_id=chat_id,
        text=text,
        text_format=text_format,
        attachments=attachments,
    )


def _deliver_alert_to_dm(max_user_id: int, payload: dict[str, Any]) -> bool:
    text, text_format = _payload_to_max_formatted(payload)
    attachments = _payload_attachments(payload)
    return _send_alert_with_image_fallback(
        user_id=max_user_id,
        chat_id=None,
        text=text,
        text_format=text_format,
        attachments=attachments,
    )


def _send_alert_with_image_fallback(
    *,
    user_id: int | None,
    chat_id: int | None,
    text: str,
    attachments: list[dict[str, Any]],
    text_format: str | None = None,
) -> bool:
    """Send; on Max image-upload errors retry without image (keep keyboard)."""
    try:
        _throttled_send(
            user_id=user_id,
            chat_id=chat_id,
            text=text,
            attachments=attachments or None,
            text_format=text_format,
        )
        return False
    except max_api.MaxApiError as exc:
        if not attachments or not max_api.is_image_upload_error(exc):
            raise
        stripped = [a for a in attachments if a.get("type") != "image"]
        if len(stripped) == len(attachments):
            raise
        logger.warning(
            "Max image upload failed (%s); retrying without image",
            exc,
        )
        _throttled_send(
            user_id=user_id,
            chat_id=chat_id,
            text=text,
            attachments=stripped or None,
            text_format=text_format,
        )
        return True


def _unwrap_md_marker(text: str, marker: str) -> str:
    """Strip non-overlapping ``marker…marker`` wrappers in linear time (no ReDoS)."""
    mlen = len(marker)
    if mlen == 0 or not text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith(marker, i):
            j = text.find(marker, i + mlen)
            if j != -1:
                out.append(text[i + mlen : j])
                i = j + mlen
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _markdown_to_plain(text: str) -> str:
    """Best-effort markdown → plain without backtracking regexes."""
    plain = _unwrap_md_marker(text, "`")
    plain = _unwrap_md_marker(plain, "**")
    plain = _unwrap_md_marker(plain, "__")
    plain = _unwrap_md_marker(plain, "*")
    plain = _unwrap_md_marker(plain, "_")
    return plain


def _payload_to_plain_text(payload: dict[str, Any]) -> str:
    raw = str(payload.get("text") or "")
    fmt = str(payload.get("text_format") or "plain").strip().lower()
    if fmt == "html":
        # Linear tag strip (same approach as translate.telegram_html_to_plain).
        from translate import telegram_html_to_plain

        return telegram_html_to_plain(raw).strip()
    if fmt == "markdown":
        return _markdown_to_plain(raw).strip()
    return raw.strip()


_MAX_TEXT_LIMIT = 4000
_MAX_KEEP_TAGS = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "del",
        "code",
        "pre",
        "blockquote",
        "mark",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }
)
_MAX_TAG_ALIAS = {"strike": "s"}


def _tag_name_and_rest(inner: str) -> tuple[bool, str, str]:
    s = (inner or "").strip()
    closing = s.startswith("/")
    if closing:
        s = s[1:].lstrip()
    i = 0
    while i < len(s) and (s[i].isalnum() or s[i] in "-_"):
        i += 1
    return closing, s[:i].lower(), s[i:]


def _attr_href(rest: str) -> str:
    raw = rest or ""
    lower = raw.lower()
    pos = 0
    while True:
        idx = lower.find("href", pos)
        if idx == -1:
            return ""
        if idx > 0 and raw[idx - 1] not in " \t\n\r/":
            pos = idx + 1
            continue
        j = idx + 4
        while j < len(raw) and raw[j] in " \t":
            j += 1
        if j >= len(raw) or raw[j] != "=":
            pos = idx + 1
            continue
        j += 1
        while j < len(raw) and raw[j] in " \t":
            j += 1
        if j >= len(raw):
            return ""
        quote = raw[j]
        if quote in "\"'":
            k = raw.find(quote, j + 1)
            if k == -1:
                return raw[j + 1 :].strip()
            return raw[j + 1 : k]
        k = j
        while k < len(raw) and raw[k] not in " \t":
            k += 1
        return raw[j:k]


def _max_href_ok(href: str) -> bool:
    h = (href or "").strip()
    if not h or '"' in h:
        return False
    low = h.lower()
    return (
        low.startswith("https://")
        or low.startswith("http://")
        or low.startswith("max://")
    )


def telegram_html_to_max_html(text: str) -> str:
    """Rewrite Telegram HTML to the MAX HTML subset (linear scan, no ReDoS)."""
    raw = text or ""
    out: list[str] = []
    stack: list[str | None] = []
    scan = 0
    n = len(raw)
    while scan < n:
        start = raw.find("<", scan)
        if start == -1:
            out.append(raw[scan:])
            break
        out.append(raw[scan:start])
        end = raw.find(">", start)
        if end == -1:
            out.append(raw[start:])
            break
        inner = raw[start + 1 : end]
        scan = end + 1
        closing, name, rest = _tag_name_and_rest(inner)
        if not name:
            continue
        if name == "br":
            if not closing:
                out.append("\n")
            continue
        mapped = _MAX_TAG_ALIAS.get(name, name)
        emit: str | None = None
        href = ""
        if mapped == "a":
            if closing:
                emit = "a"
            else:
                href = _attr_href(rest)
                emit = "a" if _max_href_ok(href) else None
        elif mapped in _MAX_KEEP_TAGS:
            emit = mapped
        if closing:
            if stack:
                top = stack.pop()
                if top:
                    out.append(f"</{top}>")
            continue
        self_closing = inner.rstrip().endswith("/")
        if self_closing:
            continue
        stack.append(emit)
        if emit == "a":
            out.append(f'<a href="{href}">')
        elif emit:
            out.append(f"<{emit}>")
    while stack:
        top = stack.pop()
        if top:
            out.append(f"</{top}>")
    return "".join(out)


def _limit_max_text(
    text: str,
    text_format: str | None,
    *,
    fallback_plain: str,
) -> tuple[str, str | None]:
    body = (text or "").strip() or " "
    fmt = (text_format or "").strip().lower() or None
    if fmt not in ("html", "markdown"):
        fmt = None
    if len(body) <= _MAX_TEXT_LIMIT:
        return body, fmt
    # Truncating markup can split a tag; oversized posts go out as plain.
    plain = (fallback_plain or body).strip() or " "
    return plain[:_MAX_TEXT_LIMIT], None


def _payload_to_max_formatted(payload: dict[str, Any]) -> tuple[str, str | None]:
    raw = str(payload.get("text") or "")
    fmt = str(payload.get("text_format") or "plain").strip().lower()
    if fmt == "html":
        converted = telegram_html_to_max_html(raw).strip()
        return _limit_max_text(
            converted,
            "html",
            fallback_plain=_payload_to_plain_text(payload),
        )
    if fmt == "markdown":
        return _limit_max_text(
            raw.strip(),
            "markdown",
            fallback_plain=_payload_to_plain_text(payload),
        )
    return _limit_max_text(raw.strip(), None, fallback_plain=raw.strip())


def _image_attachment(photo_url: str) -> dict[str, Any] | None:
    """Build Max image attachment.

    Download → Max ``/uploads`` → token. Temp file is always deleted inside
    ``upload_image_from_url`` (success or error). Fall back to URL if upload fails.
    """
    photo = (photo_url or "").strip()
    if not photo.startswith("https://"):
        return None
    try:
        tok = max_api.upload_image_from_url(photo)
        if tok:
            # Max may still be processing; brief pause avoids attachment.not.ready.
            time.sleep(0.4)
            return {"type": "image", "payload": {"token": tok}}
    except Exception as exc:
        logger.warning("Max image upload via /uploads failed: %s", exc)
    return {"type": "image", "payload": {"url": photo}}


def _payload_attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    photo = str(payload.get("photo_url") or "").strip()
    image = _image_attachment(photo) if photo else None
    if image is not None:
        out.append(image)
    buttons = payload.get("buttons")
    rows: list[list[dict[str, Any]]] = []
    if isinstance(buttons, list):
        row: list[dict[str, Any]] = []
        for btn in buttons:
            if not isinstance(btn, dict):
                continue
            label = str(btn.get("text") or "").strip()[:64]
            href = str(btn.get("url") or "").strip()
            if not label or not href.startswith("https://"):
                continue
            row.append({"type": "link", "text": label, "url": href})
            if len(row) >= 3:
                rows.append(row)
                row = []
            if len(rows) >= 3:
                break
        if row and len(rows) < 3:
            rows.append(row)
    if rows:
        out.append({"type": "inline_keyboard", "payload": {"buttons": rows}})
    return out


def _throttled_send(
    *,
    user_id: int | None = None,
    chat_id: int | None = None,
    text: str,
    attachments: list[dict[str, Any]] | None = None,
    text_format: str | None = None,
) -> dict[str, Any]:
    peer = f"u:{user_id}" if user_id is not None else f"c:{chat_id}"
    # Egress (proxy probe/pick + commands/subscription bootstrap) is
    # ensured here, immediately before sending — never at bot startup.
    ensure_max_ready_for_send()
    with _throttle_lock:
        now = time.monotonic()
        last = _last_send_at.get(peer, 0.0)
        wait = _MSG_MIN_INTERVAL - (now - last)
        if wait > 0:
            time.sleep(wait)
        result = max_api.send_message(
            text=text,
            user_id=user_id,
            chat_id=chat_id,
            attachments=attachments,
            text_format=text_format,
            # MAX must not fetch URLs from alert text itself (link previews
            # would hand MAX our page URLs + fetch timing; buttons stay
            # click-only for the user).
            disable_link_preview=True,
        )
        _last_send_at[peer] = time.monotonic()
        return result


def parse_ingest_public_id(path: str) -> str | None:
    """Return public_id from ``/hooks/max/d/{id}`` or None."""
    raw = (path or "").split("?", 1)[0]
    if not raw.startswith(MAX_INGEST_PREFIX):
        return None
    pid = raw[len(MAX_INGEST_PREFIX) :].strip("/")
    if "/" in pid or not _PUBLIC_ID_RE.fullmatch(pid):
        return None
    return pid


def our_ingest_public_id_from_url(url: str) -> str | None:
    """If ``url`` is this bot's Max ingest endpoint, return public_id."""
    from config import PUBLIC_BASE_URL
    from urllib.parse import urlparse

    text = (url or "").strip()
    if not text:
        return None
    base = (PUBLIC_BASE_URL or "").rstrip("/")
    if not base.startswith("https://"):
        return None
    try:
        parts = urlparse(text)
        base_parts = urlparse(base)
    except Exception:
        return None
    if (parts.scheme or "").lower() != "https":
        return None
    if (parts.hostname or "").lower() != (base_parts.hostname or "").lower():
        return None
    return parse_ingest_public_id(parts.path or "")


def link_code_candidates(text: str) -> list[str]:
    """Hex link codes from a bare paste or a full Max onboarding message."""
    raw = (text or "").strip()
    if not raw:
        return []
    upper = raw.upper()
    if re.fullmatch(r"[0-9A-F]{6,32}", upper):
        return [upper]
    found: list[str] = []
    seen: set[str] = set()
    for match in _LINK_CODE_TOKEN_RE.finditer(raw):
        code = match.group(1).upper()
        if code not in seen:
            seen.add(code)
            found.append(code)
    return found


def _resolve_one_link_code(
    db: Database, code: str
) -> tuple[Any | None, str | None]:
    """Validate a single normalized Max link code (no extraction)."""
    raw = (code or "").strip().upper()
    if not raw or len(raw) < 6 or len(raw) > 32:
        return None, "max_invalid_code"
    link = db.get_max_link_code(raw)
    if link is None:
        return None, "max_invalid_code"
    if link.consumed_at:
        return None, "max_code_used"
    try:
        expires = datetime.fromisoformat(
            str(link.expires_at or "").replace("Z", "+00:00")
        )
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires < datetime.now(timezone.utc):
            return None, "max_code_expired"
    except Exception:
        return None, "max_code_expired"
    dest = db.get_max_destination_by_id(int(link.dest_id))
    if dest is None or not dest.enabled:
        return None, "max_invalid_code"
    if dest.kind not in ("dm", "chat", "channel"):
        return None, "max_invalid_code"
    if int(dest.max_user_id) != int(link.max_user_id):
        return None, "max_invalid_code"
    return dest, None


def resolve_link_code(
    db: Database, text: str
) -> tuple[Any | None, str | None, str]:
    """Validate a Max link code from a bare code or pasted Max message.

    Returns ``(destination, None, CODE)`` on success, or ``(None, i18n_key, "")``
    on failure. Does not consume the code — caller should
    ``consume_max_link_code`` with the returned CODE.
    """
    candidates = link_code_candidates(text)
    if not candidates:
        return None, "max_invalid_code", ""
    last_err = "max_invalid_code"
    for code in candidates:
        dest, err = _resolve_one_link_code(db, code)
        if dest is not None:
            return dest, None, code
        if err in ("max_code_used", "max_code_expired"):
            last_err = err
    return None, last_err, ""


def send_plain_dm(max_user_id: int, text: str) -> None:
    """Send a plain text DM (wizard sample / direct delivery)."""
    _throttled_send(
        user_id=int(max_user_id),
        text=(text or " ")[:4000],
    )


def send_plain_to_destination(dest: Any, text: str) -> None:
    """Send plain text to a Max destination (DM or chat)."""
    user_id, chat_id = peer_ids_for_destination(dest)
    _throttled_send(
        user_id=user_id,
        chat_id=chat_id,
        text=(text or " ")[:4000],
    )


def deliver_alert_payload(max_user_id: int, payload: dict[str, Any]) -> None:
    """Fan-out an outbound-webhook-shaped payload to a Max DM (legacy helper)."""
    _deliver_alert_to_dm(int(max_user_id), payload)
