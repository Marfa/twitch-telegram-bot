"""Audio-watch pairing, hook intake, and delivery (Telegram DM or Twitch chat)."""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from typing import Any

from audio_watch_detect import (
    EVENT_RESOLVED,
    PROBLEM_GAME_INAUDIBLE,
    PROBLEM_GAME_LOUDER,
)

logger = logging.getLogger(__name__)

BETA_ID = "audio-watch"
AGENT_STALE_SEC = 90
VALID_EVENTS = frozenset(
    {PROBLEM_GAME_LOUDER, PROBLEM_GAME_INAUDIBLE, EVENT_RESOLVED, "heartbeat"}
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
    if not beta_features.is_enabled(db, owner_id, BETA_ID):
        return 403, {"ok": False, "error": "beta_required"}
    seen = int(time.time() if now is None else now)
    st = (status or "").strip()
    if st not in VALID_STATUS:
        st = str(watch.agent_status or "")
    db.touch_audio_watch_agent(owner_id, seen_at=seen, status=st)
    if kind == "heartbeat":
        return 200, {"ok": True, "deliver": False}
    if not watch.enabled:
        return 200, {"ok": True, "deliver": False}
    if kind == EVENT_RESOLVED:
        if not watch.last_problem:
            return 200, {"ok": True, "deliver": False}
    elif watch.last_problem == kind:
        return 200, {"ok": True, "deliver": False}
    dest = watch.dest if watch.dest in ("telegram", "chat") else "telegram"
    if dest == "chat":
        auth = db.get_chat_auth(owner_id)
        if not auth or not auth.refresh_token:
            return 409, {
                "ok": False,
                "error": "chat_auth_required",
                "owner_id": owner_id,
                "event": kind,
                "dest": dest,
            }
    return 200, {
        "ok": True,
        "deliver": True,
        "owner_id": owner_id,
        "event": kind,
        "dest": dest,
    }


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
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    text = t(message_key(event), lang)
    if dest == "chat":
        twitch = application.bot_data.get("twitch")
        auth = db.get_chat_auth(owner_id)
        if twitch is None or not auth or not auth.refresh_token:
            return False
        try:
            token_data = twitch.refresh_user_token(auth.refresh_token)
            access = token_data.get("access_token") or ""
            new_refresh = token_data.get("refresh_token") or auth.refresh_token
            if new_refresh and new_refresh != auth.refresh_token:
                db.upsert_chat_auth(
                    owner_id,
                    twitch_user_id=auth.twitch_user_id,
                    twitch_login=auth.twitch_login,
                    refresh_token=new_refresh,
                )
            if not access:
                return False
            twitch.send_chat_message(
                access,
                broadcaster_id=str(auth.twitch_user_id),
                sender_id=str(auth.twitch_user_id),
                message=text[:500],
            )
        except Exception as exc:
            logger.warning(
                "audio_watch chat send failed owner=%s: %s",
                owner_id,
                type(exc).__name__,
            )
            return False
    else:
        try:
            await application.bot.send_message(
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
    if event == EVENT_RESOLVED:
        db.set_audio_watch_problem(owner_id, "")
    else:
        db.set_audio_watch_problem(owner_id, event)
    return True
