"""Audio-watch pairing, hook intake, and delivery (Telegram DM or Twitch chat)."""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from typing import Any

from audio_watch_detect import (
    EVENT_RESOLVED,
    EVENT_STREAM_ENDED,
    PROBLEM_GAME_INAUDIBLE,
    PROBLEM_GAME_LOUDER,
)

logger = logging.getLogger(__name__)

BETA_ID = "audio-watch"
AGENT_STALE_SEC = 90
VALID_EVENTS = frozenset(
    {
        PROBLEM_GAME_LOUDER,
        PROBLEM_GAME_INAUDIBLE,
        EVENT_RESOLVED,
        EVENT_STREAM_ENDED,
        "heartbeat",
    }
)
VALID_STATUS = frozenset(
    {"offline", "waiting", "listening", "problem", "no_obs"}
)


def hash_pair_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_pair_token() -> str:
    return secrets.token_urlsafe(18)


def ensure_pair_token(db: Any, owner_id: int, *, rotate: bool = False) -> str:
    watch = db.ensure_audio_watch(owner_id)
    if watch.pair_token and watch.pair_hash and not rotate:
        return watch.pair_token
    token = new_pair_token()
    db.set_audio_watch_pair(
        owner_id, pair_hash=hash_pair_token(token), pair_token=token
    )
    return token


def agent_online(watch: Any, *, now: int | None = None) -> bool:
    seen = int(getattr(watch, "last_seen_at", 0) or 0)
    if seen <= 0:
        return False
    ts = int(time.time() if now is None else now)
    return (ts - seen) <= AGENT_STALE_SEC


def hook_url() -> str:
    from config import PUBLIC_BASE_URL

    if not PUBLIC_BASE_URL:
        return ""
    return f"{PUBLIC_BASE_URL}/hooks/audio-watch"


def agent_download_url() -> str:
    from config import PUBLIC_BASE_URL

    base = PUBLIC_BASE_URL or "https://twitchbot.games"
    return f"{base}/download/audio-watch-agent.zip"


def build_agent_zip() -> bytes:
    """Pack standalone Windows audio-watch agent files into an in-memory zip."""
    import io
    import zipfile
    from pathlib import Path

    root = Path(__file__).resolve().parent
    agent_dir = root / "agent" / "audio_watch"
    files = [
        (agent_dir / "run.py", "TwitchAudioWatch/run.py"),
        (agent_dir / "obs.py", "TwitchAudioWatch/obs.py"),
        (agent_dir / "streamlabs.py", "TwitchAudioWatch/streamlabs.py"),
        (agent_dir / "wasapi_meter.py", "TwitchAudioWatch/wasapi_meter.py"),
        (agent_dir / "ws.py", "TwitchAudioWatch/ws.py"),
        (agent_dir / "README.md", "TwitchAudioWatch/README.md"),
        (root / "audio_watch_detect.py", "TwitchAudioWatch/audio_watch_detect.py"),
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src, arcname in files:
            if src.is_file():
                zf.write(src, arcname=arcname)
    return buf.getvalue()


def process_audio_watch_event(
    db: Any,
    *,
    token: str,
    event: str,
    status: str = "",
    now: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate a paired agent POST. Delivery is left to the caller."""
    import beta as beta_features

    raw = (token or "").strip()
    kind = (event or "").strip()
    if not raw or kind not in VALID_EVENTS:
        return 400, {"ok": False, "error": "bad_request"}
    watch = db.get_audio_watch_by_pair_hash(hash_pair_token(raw))
    if watch is None:
        return 401, {"ok": False, "error": "unauthorized"}
    owner_id = int(watch.owner_id)
    lang = _owner_lang(db, owner_id)
    if not beta_features.is_enabled(db, owner_id, BETA_ID):
        return 403, {"ok": False, "error": "beta_required", "lang": lang}
    seen = int(time.time() if now is None else now)
    st = (status or "").strip()
    if st not in VALID_STATUS:
        st = str(watch.agent_status or "")
    db.touch_audio_watch_agent(owner_id, seen_at=seen, status=st)
    if kind == "heartbeat":
        return 200, {"ok": True, "deliver": False, "lang": lang}
    if kind == EVENT_STREAM_ENDED:
        return 200, {
            "ok": True,
            "deliver": True,
            "owner_id": owner_id,
            "event": kind,
            "dest": "telegram",
            "lang": lang,
        }
    if not watch.enabled:
        return 200, {"ok": True, "deliver": False, "lang": lang}
    if kind == EVENT_RESOLVED:
        if not watch.last_problem:
            return 200, {"ok": True, "deliver": False, "lang": lang}
    elif watch.last_problem == kind:
        return 200, {"ok": True, "deliver": False, "lang": lang}
    dest = "telegram"
    return 200, {
        "ok": True,
        "deliver": True,
        "owner_id": owner_id,
        "event": kind,
        "dest": dest,
        "lang": lang,
    }


def _owner_lang(db: Any, owner_id: int) -> str:
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES

    loc = ""
    try:
        loc = str(db.get_user_locale(owner_id) or "")
    except Exception:
        loc = ""
    return loc if loc in SUPPORTED_LOCALES else DEFAULT_LOCALE


def message_key(event: str) -> str:
    if event == PROBLEM_GAME_LOUDER:
        return "audio_watch_msg_game_louder"
    if event == PROBLEM_GAME_INAUDIBLE:
        return "audio_watch_msg_game_inaudible"
    return "audio_watch_msg_resolved"


async def deliver_audio_watch(
    application: Any,
    *,
    owner_id: int,
    event: str,
    dest: str,
) -> bool:
    from i18n import DEFAULT_LOCALE, dm_main_menu_keyboard, t

    db = application.bot_data["db"]
    if event == EVENT_STREAM_ENDED:
        return await _purge_audio_watch_alerts(application, owner_id)
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    text = t(message_key(event), lang)
    _ = dest
    try:
        sent = await application.bot.send_message(
            owner_id,
            text,
            reply_markup=dm_main_menu_keyboard(lang),
        )
    except Exception as exc:
        logger.warning(
            "audio_watch telegram send failed owner=%s: %s",
            owner_id,
            type(exc).__name__,
        )
        return False
    mid = int(getattr(sent, "message_id", 0) or 0)
    if mid > 0:
        ids = db.get_audio_watch_message_ids(owner_id)
        if mid not in ids:
            ids.append(mid)
        db.set_audio_watch_message_ids(owner_id, ids)
    if event == EVENT_RESOLVED:
        db.set_audio_watch_problem(owner_id, "")
    else:
        db.set_audio_watch_problem(owner_id, event)
    return True


async def _purge_audio_watch_alerts(application: Any, owner_id: int) -> bool:
    from bot_helpers import delete_chat_message

    db = application.bot_data["db"]
    left: list[int] = []
    for mid in db.get_audio_watch_message_ids(owner_id):
        try:
            await delete_chat_message(
                application.bot, owner_id, mid, kind="bot_own"
            )
        except Exception as exc:
            text = str(exc).lower()
            if "not found" in text or "message to delete not found" in text:
                continue
            logger.warning(
                "audio_watch delete failed owner=%s: %s",
                owner_id,
                type(exc).__name__,
            )
            left.append(mid)
    db.set_audio_watch_message_ids(owner_id, left)
    if not left:
        db.set_audio_watch_problem(owner_id, "")
    return not left
