from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import requests

from config import (
    TWITCH_CLIENT_ID,
    TWITCH_CLIENT_SECRET,
)

FOLLOWS_SCOPE = "user:read:follows"
# Channel followers list (own channel / mod) — Follow/Unfollow monitor.
FOLLOWERS_SCOPE = "moderator:read:followers"
SCHEDULE_SCOPE = "channel:manage:schedule"
# Create Clip From VOD (POST /helix/videos/clips) — broadcaster token.
CLIPS_MANAGE_SCOPE = "channel:manage:clips"
SUBSCRIPTIONS_SCOPE = "user:read:subscriptions"
WHISPERS_SCOPE = "user:read:whispers"
CHAT_READ_SCOPE = "user:read:chat"
CHAT_WRITE_SCOPE = "user:write:chat"
CHAT_OAUTH_SCOPES = f"{CHAT_READ_SCOPE} {CHAT_WRITE_SCOPE}"
# Guest Star / Stream Together (collab alerts for own channel).
GUEST_STAR_SCOPE = "channel:read:guest_star"
# Schedule publish may overwrite twitch_sync used by follow import — keep both.
SCHEDULE_OAUTH_SCOPES = f"{SCHEDULE_SCOPE} {FOLLOWS_SCOPE}"
# One authorize → one refresh covers every Twitch feature that stores a user token.
BOT_TWITCH_OAUTH_SCOPES = " ".join(
    [
        FOLLOWS_SCOPE,
        FOLLOWERS_SCOPE,
        SCHEDULE_SCOPE,
        CLIPS_MANAGE_SCOPE,
        SUBSCRIPTIONS_SCOPE,
        WHISPERS_SCOPE,
        CHAT_READ_SCOPE,
        CHAT_WRITE_SCOPE,
        GUEST_STAR_SCOPE,
    ]
)

logger = logging.getLogger(__name__)

TWITCH_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?twitch\.tv/([a-zA-Z0-9_]{4,25})",
    re.IGNORECASE,
)
TWITCH_TEAM_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?twitch\.tv/team/([a-zA-Z0-9_]{1,50})",
    re.IGNORECASE,
)
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{4,25}$")
# First path segment of twitch.tv/… that is never a channel login.
TWITCH_PATH_RESERVED = frozenset(
    {
        "team",
        "directory",
        "downloads",
        "jobs",
        "p",
        "products",
        "turbo",
        "settings",
        "search",
        "subscriptions",
        "inventory",
        "wallet",
        "drops",
        "prime",
        "popout",
        "embed",
        "videos",
        "clips",
        "about",
        "schedule",
    }
)
TEAM_USER_ID_PREFIX = "team:"
TEAM_MEMBERS_CACHE_TTL_SEC = 3600

# Helix stream tags for Drops-enabled (EN + RU + short "Drops"), compared casefold.
_DROPS_ENABLED_TAG_NEEDLES = ("drops enabled", "drops включены", "drops")
_DROPS_ENABLED_TAG = "Drops Enabled"  # back-compat label
_TWITCHDROPS_APP_BASE = "https://twitchdrops.app"
_TWITCHDROPS_APP_UA = "Mozilla/5.0 (compatible; MarfaTwitchTelegramBot/1.0)"
# ponytail: in-process game_id→slug for catalog links; ceiling = process lifetime.
_twitchdrops_app_slug_by_game_id: dict[str, str] = {}
# IGDB ExternalGameSource / legacy ExternalGameCategory: Twitch = 14
_IGDB_EXTERNAL_TWITCH = 14
_FALLBACK_GAMES = (
    "Elden Ring",
    "Cyberpunk 2077",
    "Counter-Strike 2",
    "Dota 2",
    "League of Legends",
    "Minecraft",
    "GTA V",
    "The Witcher 3",
    "Baldur's Gate 3",
    "Just Chatting",
)


# Twitch Helix category id for Just Chatting (non-game; IGDB summary is unsuitable).
JUST_CHATTING_GAME_ID = "509658"
# Non-game Helix categories where RGG Land current game may own the cover.
RETRO_GAME_ID = "27284"
_RGG_COVER_HELIX_NON_GAME_IDS = frozenset({JUST_CHATTING_GAME_ID, RETRO_GAME_ID})
_RGG_COVER_HELIX_NON_GAME_NAMES = frozenset({"just chatting", "retro"})


def helix_is_rgg_non_game_category(
    game_id: str | int | None = "",
    game_name: str | None = "",
) -> bool:
    """True for Helix Just Chatting / Retro (RGG cover may take priority)."""
    gid = str(game_id or "").strip()
    if gid and gid in _RGG_COVER_HELIX_NON_GAME_IDS:
        return True
    name = str(game_name or "").strip().casefold()
    return bool(name) and name in _RGG_COVER_HELIX_NON_GAME_NAMES

GAME_COVER_IMAGE_ID = "__game_cover__"
# BotHub Nano Banana 2 cover from game description — generated at alert send time.
AI_GAME_COVER_IMAGE_ID = "__ai_game_cover__"
STREAM_PREVIEW_IMAGE_ID = "__stream_preview__"
# Legacy id: muted MP4 sent as Telegram Animation (GIF-like autoplay).
STREAM_VIDEO_PREVIEW_IMAGE_ID = "__stream_video_preview__"
# Muted MP4 sent as Telegram Video (client may autoplay if enabled).
STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID = "__stream_file_video_preview__"
BOX_ART_WIDTH = 1920
BOX_ART_HEIGHT = 2560
STREAM_THUMB_WIDTH = 1280
STREAM_THUMB_HEIGHT = 720
# Twitch-style placeholder when Helix never fills category for game_cover alerts.
GAME_COVER_FALLBACK_PATH = (
    Path(__file__).resolve().parent / "assets" / "game_cover_fallback.webp"
)
_GAME_COVER_FALLBACK_JPEG: bytes | None = None


def is_game_cover_image(image_file_id: str | None) -> bool:
    return (image_file_id or "") == GAME_COVER_IMAGE_ID


def is_ai_game_cover_image(image_file_id: str | None) -> bool:
    return (image_file_id or "") == AI_GAME_COVER_IMAGE_ID


def is_stream_preview_image(image_file_id: str | None) -> bool:
    return (image_file_id or "") == STREAM_PREVIEW_IMAGE_ID


def is_stream_video_preview_image(image_file_id: str | None) -> bool:
    """GIF-like Animation preview (autoplay)."""
    return (image_file_id or "") == STREAM_VIDEO_PREVIEW_IMAGE_ID


def is_stream_file_video_preview_image(image_file_id: str | None) -> bool:
    """Muted Video message preview (not Animation)."""
    return (image_file_id or "") == STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID


def is_stream_capture_preview_image(image_file_id: str | None) -> bool:
    """Either GIF Animation or muted Video — both need streamlink capture."""
    return is_stream_video_preview_image(image_file_id) or is_stream_file_video_preview_image(
        image_file_id
    )


def is_dynamic_alert_image(image_file_id: str | None) -> bool:
    """Sentinel ids resolved at send time (not a Telegram file_id)."""
    return (
        is_game_cover_image(image_file_id)
        or is_ai_game_cover_image(image_file_id)
        or is_stream_preview_image(image_file_id)
        or is_stream_capture_preview_image(image_file_id)
    )


# Prefix so a custom GIF/animation file_id is not sent later as send_photo.
CUSTOM_ANIMATION_IMAGE_PREFIX = "anim:"


def custom_animation_image_id(file_id: str) -> str:
    return f"{CUSTOM_ANIMATION_IMAGE_PREFIX}{file_id}"


def is_custom_animation_image(image_file_id: str | None) -> bool:
    fid = image_file_id or ""
    return fid.startswith(CUSTOM_ANIMATION_IMAGE_PREFIX) and len(fid) > len(
        CUSTOM_ANIMATION_IMAGE_PREFIX
    )


def telegram_media_file_id(image_file_id: str | None) -> str | None:
    """Telegram file_id for get_file / send_*; strips the custom-animation prefix."""
    fid = (image_file_id or "").strip()
    if not fid:
        return None
    if fid.startswith(CUSTOM_ANIMATION_IMAGE_PREFIX):
        raw = fid[len(CUSTOM_ANIMATION_IMAGE_PREFIX) :].strip()
        return raw or None
    return fid


def game_cover_fallback_photo_bytes() -> bytes | None:
    """JPEG bytes for Twitch's empty-category box-art placeholder, or None if missing."""
    global _GAME_COVER_FALLBACK_JPEG
    if _GAME_COVER_FALLBACK_JPEG is not None:
        return _GAME_COVER_FALLBACK_JPEG
    path = GAME_COVER_FALLBACK_PATH
    if not path.is_file():
        logger.warning("game cover fallback missing: %s", path)
        return None
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(path) as img:
            rgb = img.convert("RGB")
            buf = BytesIO()
            rgb.save(buf, format="JPEG", quality=90)
            _GAME_COVER_FALLBACK_JPEG = buf.getvalue()
    except Exception:
        logger.exception("Failed to load game cover fallback from %s", path)
        return None
    return _GAME_COVER_FALLBACK_JPEG


def format_stream_thumbnail_url(
    thumbnail_template: str,
    *,
    width: int = STREAM_THUMB_WIDTH,
    height: int = STREAM_THUMB_HEIGHT,
    cache_bust: bool = False,
) -> str | None:
    """Fill Helix thumbnail templates.

    Live previews use ``{width}x{height}``; VOD/archive thumbs use
    ``%{width}x%{height}``. Replace the ``%{}`` form first so a naive
    ``{width}`` swap does not leave a broken ``%1280x%720`` URL.
    """
    thumb = str(thumbnail_template or "").strip()
    if not thumb:
        return None
    has_template = any(
        tok in thumb for tok in ("%{width}", "%{height}", "{width}", "{height}")
    )
    w, h = str(int(width)), str(int(height))
    url = (
        thumb.replace("%{width}", w)
        .replace("%{height}", h)
        .replace("{width}", w)
        .replace("{height}", h)
    )
    # Only Twitch's fixed URL template needs a query bust. External snapshot URLs
    # (Kick rejects any query with HTTP 400) must stay exactly as returned.
    if cache_bust and has_template:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}t={int(time.time())}"
    return url


def template_has_game_placeholder(template: str) -> bool:
    text = template or ""
    return (
        "{game}" in text
        or "{game_igdb}" in text
        or "{game_steam}" in text
        or "{gaugedb}" in text
        or "{steam_price}" in text
        or "{steam_discount}" in text
        or "{steam_players}" in text
        or "{steam_peak}" in text
    )


def format_box_art_url(
    box_art_template: str,
    *,
    width: int = BOX_ART_WIDTH,
    height: int = BOX_ART_HEIGHT,
) -> str:
    return (
        str(box_art_template)
        .replace("{width}", str(width))
        .replace("{height}", str(height))
    )


def _stream_game_fields(payload: dict[str, Any]) -> tuple[str, str]:
    """game_id/game_name from a Helix stream, or category{id,name} from a schedule segment."""
    game_id = str(payload.get("game_id") or "").strip()
    game_name = str(payload.get("game_name") or "").strip()
    if game_id or (game_name and game_name != "—"):
        return game_id, game_name
    cat = payload.get("category")
    if isinstance(cat, dict):
        return (
            str(cat.get("id") or "").strip(),
            str(cat.get("name") or "").strip(),
        )
    return game_id, game_name


def box_art_cdn_url(
    game_id: str,
    *,
    width: int = BOX_ART_WIDTH,
    height: int = BOX_ART_HEIGHT,
    igdb: bool = False,
) -> str:
    gid = str(game_id or "").strip()
    mid = f"{gid}_IGDB" if igdb else gid
    return f"https://static-cdn.jtvnw.net/ttv-boxart/{mid}-{width}x{height}.jpg"


def _try_rgg_game_cover_url(
    stream: dict[str, Any] | None,
    twitch: "TwitchClient",
) -> str | None:
    """IGDB cover from RGG «В процессе» when Helix is Just Chatting / Retro.

    Skips when Helix is a real game category, or RGG has only «Пройдено»
    (no in-progress game) — Helix box art wins then.
    """
    resolve = getattr(twitch, "resolve_igdb_cover_by_game_name", None)
    if not callable(resolve):
        return None
    try:
        import rgg_land as rgg
    except Exception:
        return None
    payload = stream or {}
    title = str(payload.get("title") or "")
    if not rgg.stream_title_mentions_rgg(title):
        return None
    game_id, game_name = _stream_game_fields(payload)
    # Empty Helix category: allow RGG; real games keep Helix cover.
    if (game_id or game_name) and not helix_is_rgg_non_game_category(
        game_id, game_name
    ):
        return None
    login = str(
        payload.get("user_login") or payload.get("user_name") or ""
    ).strip()
    if not login:
        return None
    try:
        # Player page needed for «В процессе» vs «Пройдено».
        snap = rgg.get_player_snapshot(login, need_turn_cell=True)
        if not bool(getattr(snap, "in_progress", False)):
            return None
        game = str(getattr(snap, "game", "") or "").strip()
    except Exception:
        logger.warning(
            "RGG game cover snapshot failed login=%s",
            login[:32],
            exc_info=True,
        )
        return None
    return resolve(game)


def resolve_sub_image_photo(
    sub,
    stream: dict[str, Any] | None,
    twitch: "TwitchClient | None",
) -> str | None:
    fid = sub.image_file_id
    if not fid:
        return None
    if is_stream_preview_image(fid) or is_stream_capture_preview_image(fid):
        return format_stream_thumbnail_url(
            str((stream or {}).get("thumbnail_url") or ""),
            cache_bust=True,
        )
    if is_game_cover_image(fid):
        if twitch is None:
            return None
        # RGG Land current game → IGDB dump cover; else Helix category box art.
        rgg_url = _try_rgg_game_cover_url(stream, twitch)
        if rgg_url:
            return rgg_url
        game_id, game_name = _stream_game_fields(stream or {})
        return twitch.resolve_box_art_url(game_id=game_id, game_name=game_name)
    if is_ai_game_cover_image(fid):
        # Generated at send time via BotHub — not a URL/file_id.
        return None
    return telegram_media_file_id(fid)


_RATE_LIMIT_MAX_RETRIES = 4
_RATE_LIMIT_MAX_WAIT_SEC = 60.0
# Helix/Fastly blips: Twitch advises retrying timeouts (not permanent failures).
_TRANSIENT_REQUEST_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
)
# Helix 5xx blips; GET only so a retried write cannot apply twice.
_TRANSIENT_STATUS_CODES = frozenset({500, 502, 503, 504})


def _retry_after_seconds(
    resp: requests.Response,
    attempt: int,
    *,
    max_wait: float | None = _RATE_LIMIT_MAX_WAIT_SEC,
) -> float:
    """Seconds after HTTP 429 (Retry-After / Ratelimit-Reset / backoff).

    The retry sleep loop keeps the default cap so one caller cannot block for
    minutes. Pass ``max_wait=None`` when recording a shared Helix dry period so
    callers shed until Twitch's own reset, not an earlier local ceiling.
    """
    def _clamp(wait: float) -> float:
        wait = max(0.5, float(wait))
        if max_wait is None:
            return wait
        return min(float(max_wait), wait)

    ra = (resp.headers.get("Retry-After") or "").strip()
    if ra:
        try:
            return _clamp(float(ra))
        except ValueError:
            pass
    reset = (
        resp.headers.get("Ratelimit-Reset")
        or resp.headers.get("RateLimit-Reset")
        or ""
    ).strip()
    if reset:
        try:
            wait = float(reset) - time.time()
            if wait > 0:
                return _clamp(wait + 0.25)
        except ValueError:
            pass
    return _clamp(float(2 ** attempt))


def _transient_backoff_seconds(attempt: int) -> float:
    """Capped exponential wait after a timeout / connection error."""
    return min(_RATE_LIMIT_MAX_WAIT_SEC, float(2 ** attempt))


def _deadline_too_close(deadline: float | None, wait: float) -> bool:
    """True when a retry after `wait` seconds would end past the deadline."""
    return deadline is not None and time.monotonic() + wait >= deadline


# One app token gives this process Helix points per minute, and every Helix
# caller shares that one bucket: the go-live poll, eventsub, drops, the follow
# monitor, clips, multihost, schedule and whispers. TwitchClient owns the window
# below so a burst in one caller cannot spend the share the others need.
_HELIX_API_PREFIX = "https://api.twitch.tv/helix/"
# Twitch publishes no per-response point cost, so one request counts as one
# point. Refine this weight when a real 429 shows an endpoint costs more.
_HELIX_POINTS_PER_REQUEST = 1
_HELIX_BUDGET_POINTS = 800
_HELIX_BUDGET_WINDOW_SEC = 60.0
# The go-live poll runs on a fixed schedule and must finish its tick, so only a
# priority caller may spend this share. It covers the poll's chunks and its
# retries over a whole window.
_HELIX_BUDGET_RESERVE_POINTS = 200


class HelixBudgetExhausted(RuntimeError):
    """The shared Helix app-token budget has no room for this request.

    Raised before the network call. A caller that serves a person turns it into
    its own refusal (chat_webapp answers HTTP 429), and a caller on a deadline
    lets its run end instead of waiting on an empty bucket.
    """

    def __init__(self, *, points: int, retry_after: float) -> None:
        self.points = points
        self.retry_after = max(1.0, float(retry_after))
        super().__init__(
            f"Helix app-token budget exhausted: {points} point(s) needed, "
            f"room in {self.retry_after:.0f}s"
        )


class _HelixBudget:
    """Sliding window of the Helix points this process spends with its app token.

    Every governed request takes its points from this window before the network
    call, so the window is the one owner of the bucket. A caller marked
    `priority` (the go-live poll) may also spend the reserved share; every other
    caller sheds with `HelixBudgetExhausted` while only the reserve is left. A
    429 from Twitch (`drained`) records the reset the server reports and sheds
    locally until then, instead of sleeping and retrying into the same bucket.
    """

    def __init__(
        self,
        *,
        points: int = _HELIX_BUDGET_POINTS,
        window_sec: float = _HELIX_BUDGET_WINDOW_SEC,
        reserve: int = _HELIX_BUDGET_RESERVE_POINTS,
    ) -> None:
        self._points = max(1, int(points))
        self._window_sec = max(1.0, float(window_sec))
        self._reserve = max(0, min(int(reserve), self._points - 1))
        self._lock = threading.Lock()
        self._spent: deque[tuple[float, int]] = deque()
        self._used = 0
        self._dry_until = 0.0

    def _trim(self, now: float) -> None:
        cutoff = now - self._window_sec
        while self._spent and self._spent[0][0] <= cutoff:
            self._used -= self._spent.popleft()[1]

    def _headroom(self, priority: bool) -> int:
        ceiling = self._points if priority else self._points - self._reserve
        return ceiling - self._used

    def _wait_for(self, points: int, priority: bool) -> float:
        """Seconds until the window frees `points` for this class of caller."""
        need = points - self._headroom(priority)
        freed = 0
        now = time.monotonic()
        for started, spent in self._spent:
            freed += spent
            if freed >= need:
                return started + self._window_sec - now
        return self._window_sec

    def admit(self, points: int, *, priority: bool = False) -> None:
        """Take `points` from the window, or raise `HelixBudgetExhausted`."""
        want = max(1, int(points))
        with self._lock:
            now = time.monotonic()
            self._trim(now)
            if now < self._dry_until:
                raise HelixBudgetExhausted(
                    points=want, retry_after=self._dry_until - now
                )
            if self._headroom(priority) >= want:
                self._spent.append((now, want))
                self._used += want
                return
            raise HelixBudgetExhausted(
                points=want, retry_after=self._wait_for(want, priority)
            )

    def drained(self, retry_after: float) -> None:
        """Twitch answered 429: shed every caller until the reported reset."""
        until = time.monotonic() + max(1.0, float(retry_after))
        with self._lock:
            self._dry_until = max(self._dry_until, until)
            # The server counted more spend than this window knows (another
            # process uses the same app token), so the count starts again at the
            # reset instead of underspending for the rest of the window.
            self._spent.clear()
            self._used = 0


def _install_rate_limit_backoff(
    session: requests.Session,
    on_unauthorized: Any | None = None,
    *,
    budget: _HelixBudget | None = None,
    is_app_token_request: Any | None = None,
) -> None:
    """Wrap Session.request: refresh a rejected token once on 401, retry on
    429 with Retry-After / exponential backoff, and retry transient network
    timeouts / connection errors and GET 5xx responses the same way.

    `on_unauthorized` takes the request headers and returns rebuilt headers to
    retry with (after refreshing the token), or None to leave the 401 as-is.
    A caller that must finish by a fixed time passes `_deadline` (monotonic
    seconds). Each attempt's timeout is capped at the time left, and a retry whose
    wait would end past the deadline does not run.

    `is_app_token_request(method, url, headers)` marks the requests that spend
    the app token's Helix bucket. Each of those takes its points from `budget`
    before the network call and sheds with `HelixBudgetExhausted` when the window
    has no room, and a 429 response fills the budget from the server's reset
    instead of sleeping through a retry chain. A caller marked with `_priority`
    may draw the reserve that the go-live poll needs.
    """
    orig = session.request

    def request(method: str, url: str, **kwargs: Any) -> requests.Response:
        deadline: float | None = kwargs.pop("_deadline", None)
        priority = bool(kwargs.pop("_priority", False))
        governed = (
            budget is not None
            and is_app_token_request is not None
            and bool(is_app_token_request(method, url, kwargs.get("headers")))
        )
        last: requests.Response | None = None
        token_refreshed = False
        for attempt in range(_RATE_LIMIT_MAX_RETRIES + 1):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if last is None:
                        raise requests.exceptions.Timeout(
                            f"deadline passed before the first attempt: {url}"
                        )
                    return last
                timeout = kwargs.get("timeout")
                if isinstance(timeout, (int, float)):
                    kwargs["timeout"] = min(float(timeout), remaining)
            if governed:
                budget.admit(_HELIX_POINTS_PER_REQUEST, priority=priority)
            try:
                last = orig(method, url, **kwargs)
            except _TRANSIENT_REQUEST_ERRORS as exc:
                wait = _transient_backoff_seconds(attempt)
                if (
                    attempt >= _RATE_LIMIT_MAX_RETRIES
                    or _deadline_too_close(deadline, wait)
                ):
                    raise
                logger.warning(
                    "HTTP %s method=%s url=%s wait=%.1fs attempt=%s",
                    type(exc).__name__,
                    method,
                    url,
                    wait,
                    attempt + 1,
                )
                time.sleep(wait)
                continue
            if (
                last.status_code == 401
                and not token_refreshed
                and on_unauthorized is not None
            ):
                new_headers = on_unauthorized(kwargs.get("headers"))
                if new_headers is not None:
                    kwargs["headers"] = new_headers
                    token_refreshed = True
                    logger.warning(
                        "HTTP 401 method=%s url=%s — refreshed token, retrying",
                        method,
                        url,
                    )
                    continue
            wait = _transient_backoff_seconds(attempt)
            if (
                last.status_code in _TRANSIENT_STATUS_CODES
                and method.upper() == "GET"
                and attempt < _RATE_LIMIT_MAX_RETRIES
                and not _deadline_too_close(deadline, wait)
            ):
                logger.warning(
                    "HTTP %s method=%s url=%s wait=%.1fs attempt=%s",
                    last.status_code,
                    method,
                    url,
                    wait,
                    attempt + 1,
                )
                time.sleep(wait)
                continue
            if governed and last.status_code == 429:
                wait = _retry_after_seconds(last, attempt, max_wait=None)
                budget.drained(wait)
                logger.warning(
                    "HTTP 429 method=%s url=%s — Helix app-credential budget "
                    "dry for %.0fs, shed to callers",
                    method,
                    url,
                    wait,
                )
                return last
            wait = _retry_after_seconds(last, attempt)
            if (
                last.status_code != 429
                or attempt >= _RATE_LIMIT_MAX_RETRIES
                or _deadline_too_close(deadline, wait)
            ):
                return last
            logger.warning(
                "HTTP 429 method=%s url=%s wait=%.1fs attempt=%s",
                method,
                url,
                wait,
                attempt + 1,
            )
            time.sleep(wait)
        assert last is not None
        return last

    session.request = request  # type: ignore[method-assign]



class TwitchClient:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._budget = _HelixBudget()
        _install_rate_limit_backoff(
            self._session,
            self._refresh_app_token_headers,
            budget=self._budget,
            is_app_token_request=self._is_app_token_request,
        )
        self._igdb_db: Any | None = None
        self._token = ""
        self._token_expires = 0.0

    def bind_igdb_db(self, db: Any) -> None:
        """Attach bot DB for local IGDB dump queries."""
        self._igdb_db = db

    def _refresh_app_token_headers(
        self, headers: Any | None
    ) -> dict[str, str] | None:
        """Force a new app token after Twitch rejects the cached one (HTTP 401).

        Returns rebuilt headers to retry with, or None when the request did not
        carry our cached app token (clips user token, token fetch, IGDB, ...).
        """
        if not headers or not self._token:
            return None
        if headers.get("Authorization") != f"Bearer {self._token}":
            return None
        self._token = ""
        self._token_expires = 0.0
        try:
            token = self._ensure_token()
        except Exception:
            logger.exception("Failed to refresh Twitch app token after 401")
            return None
        return {**headers, "Authorization": f"Bearer {token}"}

    def parse_username(self, text: str) -> str | None:
        text = text.strip()
        if not text:
            return None
        if self.parse_team_name(text):
            return None
        match = TWITCH_URL_RE.search(text)
        if match:
            login = match.group(1).lower()
            if login in TWITCH_PATH_RESERVED:
                return None
            return login
        cleaned = text.lstrip("@").lower()
        if cleaned in TWITCH_PATH_RESERVED:
            return None
        if USERNAME_RE.match(cleaned):
            return cleaned
        return None

    @staticmethod
    def parse_team_name(text: str) -> str | None:
        """Return Twitch Team slug from a /team/… URL, or None."""
        raw = (text or "").strip()
        if not raw:
            return None
        match = TWITCH_TEAM_URL_RE.search(raw)
        if not match:
            return None
        name = match.group(1).lower()
        return name or None

    @staticmethod
    def is_team_user_id(twitch_user_id: str | None) -> bool:
        return str(twitch_user_id or "").startswith(TEAM_USER_ID_PREFIX)

    @staticmethod
    def team_subscription_user_id(team_id: str) -> str:
        return f"{TEAM_USER_ID_PREFIX}{str(team_id or '').strip()}"

    @staticmethod
    def team_page_url(team_name: str) -> str:
        bare = (team_name or "").strip().lstrip("@")
        return f"https://www.twitch.tv/team/{bare}" if bare else ""

    @staticmethod
    def is_twitch_url(text: str) -> bool:
        raw = (text or "").strip()
        if TWITCH_TEAM_URL_RE.search(raw):
            return True
        return bool(TWITCH_URL_RE.search(raw))

    @staticmethod
    def is_standalone_twitch_url(text: str) -> bool:
        """True if the whole message is a channel URL (not embedded in other text)."""
        text = (text or "").strip().rstrip("/")
        if not text:
            return False
        if TWITCH_TEAM_URL_RE.fullmatch(text) is not None:
            return True
        return TWITCH_URL_RE.fullmatch(text) is not None

    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expires - 60:
            return self._token
        resp = self._session.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": TWITCH_CLIENT_ID,
                "client_secret": TWITCH_CLIENT_SECRET,
                "grant_type": "client_credentials",
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        self._token = data["access_token"]
        self._token_expires = time.time() + int(data.get("expires_in", 3600))
        return self._token

    def _headers(self) -> dict[str, str]:
        return {
            "Client-ID": TWITCH_CLIENT_ID,
            "Authorization": f"Bearer {self._ensure_token()}",
        }

    def _is_app_token_request(self, method: str, url: str, headers: Any) -> bool:
        """True when this request spends the shared Helix app-token bucket.

        A user-token Helix call (chat send, clips, schedule write) and the
        token and IGDB endpoints have their own buckets, so the governor leaves
        them alone.
        """
        if not self._token or not (url or "").startswith(_HELIX_API_PREFIX):
            return False
        return bool(headers) and headers.get("Authorization") == (
            f"Bearer {self._token}"
        )

    def get_user(self, login: str) -> dict[str, Any] | None:
        key = (login or "").strip().lstrip("@").lower()
        if not key:
            return None
        return self.get_users_by_login([key]).get(key)

    def get_users_by_login(self, logins: list[str]) -> dict[str, dict[str, Any]]:
        """Map lowercase login -> Helix user dict (max 100 logins per request)."""
        clean = []
        seen: set[str] = set()
        for raw in logins:
            login = (raw or "").strip().lstrip("@").lower()
            if not login or login in seen:
                continue
            seen.add(login)
            clean.append(login)
        if not clean:
            return {}
        out: dict[str, dict[str, Any]] = {}
        chunk_size = 100
        for i in range(0, len(clean), chunk_size):
            chunk = clean[i : i + chunk_size]
            params: list[tuple[str, str]] = [("login", login) for login in chunk]
            resp = self._session.get(
                "https://api.twitch.tv/helix/users",
                headers=self._headers(),
                params=params,
                timeout=15,
            )
            resp.raise_for_status()
            for user in resp.json().get("data", []):
                login = str(user.get("login") or "").lower()
                if login:
                    out[login] = user
        return out

    def get_team(self, name: str) -> dict[str, Any] | None:
        """Helix GET /teams?name=… — team_name, display name, id, users[]."""
        slug = (name or "").strip().lower()
        if not slug:
            return None
        resp = self._session.get(
            "https://api.twitch.tv/helix/teams",
            headers=self._headers(),
            params={"name": slug},
            timeout=15,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            return None
        team = rows[0]
        users_out: list[dict[str, str]] = []
        for raw in team.get("users") or []:
            uid = str(raw.get("user_id") or "").strip()
            login = str(raw.get("user_login") or "").strip().lower()
            if not uid or not login:
                continue
            users_out.append(
                {
                    "user_id": uid,
                    "user_login": login,
                    "user_name": str(raw.get("user_name") or login).strip() or login,
                }
            )
        team_name = str(team.get("team_name") or slug).strip().lower() or slug
        display = str(team.get("team_display_name") or team_name).strip() or team_name
        return {
            "id": str(team.get("id") or "").strip(),
            "team_name": team_name,
            "team_display_name": display,
            "users": users_out,
            "thumbnail_url": team.get("thumbnail_url"),
            "info": team.get("info") or "",
        }

    @staticmethod
    def matched_drops_tag(stream: dict[str, Any]) -> str | None:
        """Return the stream's Drops tag as stored (EN or RU), if any."""
        tags = stream.get("tags") or []
        if not isinstance(tags, list):
            return None
        needles = set(_DROPS_ENABLED_TAG_NEEDLES)
        for tag in tags:
            raw = str(tag or "").strip()
            if raw and raw.casefold() in needles:
                return raw
        return None

    @staticmethod
    def stream_has_drops_tag(stream: dict[str, Any]) -> bool:
        return TwitchClient.matched_drops_tag(stream) is not None

    def get_streams_with_drops(
        self,
        game_id: str,
        *,
        language: str | None = None,
        first: int = 40,
        limit: int = 5,
        promo_logins: set[str] | frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Live streams for a game: promo first, then Drops-tagged, then rest.

        Any language/mature. Promo only if already in Helix results (online).
        Untagged streams are included after tagged ones.
        """
        del language  # always any language for Drops alerts
        streams = self.get_streams_by_game(game_id, language=None, first=first)
        promo_set = {
            str(x).strip().casefold() for x in (promo_logins or ()) if str(x).strip()
        }

        def _login(s: dict[str, Any]) -> str:
            return str(s.get("user_login") or "").strip().casefold()

        promo = [s for s in streams if _login(s) in promo_set]
        rest = [s for s in streams if _login(s) not in promo_set]
        promo_tagged = [s for s in promo if self.stream_has_drops_tag(s)]
        promo_untagged = [s for s in promo if not self.stream_has_drops_tag(s)]
        tagged = [s for s in rest if self.stream_has_drops_tag(s)]
        untagged = [s for s in rest if not self.stream_has_drops_tag(s)]
        return (promo_tagged + promo_untagged + tagged + untagged)[: max(0, limit)]

    def fetch_twitchdrops_app_campaigns(
        self, *, sort: str = "new"
    ) -> list[dict[str, Any]]:
        """Public catalog from twitchdrops.app (no OAuth)."""
        return fetch_twitchdrops_app_campaigns(sort=sort, session=self._session)

    @staticmethod
    def twitchdrops_app_slug_for_game_id(game_id: str) -> str | None:
        gid = str(game_id or "").strip()
        if not gid:
            return None
        slug = _twitchdrops_app_slug_by_game_id.get(gid)
        return slug or None

    @staticmethod
    def twitchdrops_app_game_url(game_slug: str) -> str:
        """Public game page URL on twitchdrops.app (no HTML scrape)."""
        return twitchdrops_app_game_url(game_slug)

    def get_live_streams(
        self,
        user_ids: list[str],
        *,
        budget_sec: float | None = None,
        priority: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Helix allows at most 100 user_id params per /streams request.

        `budget_sec` caps the whole poll, for a caller on a fixed schedule (the
        60 s check_streams tick). Every chunk and its retry chain stop at that
        deadline, and an exhausted budget raises instead of returning partial
        data, so the caller keeps its previous live state for the next tick.

        `priority` marks the go-live poll: its chunks may draw the share of the
        app-token budget that `_HelixBudget` reserves, so a burst in a
        user-facing caller cannot empty the bucket before the tick runs.
        """
        if not user_ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        chunk_size = 100
        deadline = None if budget_sec is None else time.monotonic() + budget_sec
        for i in range(0, len(user_ids), chunk_size):
            chunk = user_ids[i : i + chunk_size]
            params: list[tuple[str, str]] = [("user_id", uid) for uid in chunk]
            remaining = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "Helix poll budget %.0fs hit; %s user(s) left for next tick",
                        budget_sec,
                        len(user_ids) - i,
                    )
                    raise requests.exceptions.Timeout(
                        f"Helix poll budget of {budget_sec:.0f}s exhausted"
                    )
            resp = self._session.get(
                "https://api.twitch.tv/helix/streams",
                headers=self._headers(),
                params=params,
                timeout=15 if remaining is None else max(1.0, min(15.0, remaining)),
                _deadline=deadline,
                _priority=priority,
            )
            resp.raise_for_status()
            for stream in resp.json().get("data", []):
                out[stream["user_id"]] = stream
        return out

    def get_channel(self, broadcaster_id: str) -> dict[str, Any] | None:
        """Helix Get Channel Information (last category when offline)."""
        uid = str(broadcaster_id or "").strip()
        if not uid.isdigit():
            return None
        resp = self._session.get(
            "https://api.twitch.tv/helix/channels",
            headers=self._headers(),
            params={"broadcaster_id": uid},
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        return rows[0] if rows else None

    def resolve_channel_game(
        self, login: str
    ) -> tuple[str, str]:
        """Current or last Helix category for a channel login → (game_id, game_name)."""
        user = self.get_user(login)
        if not user:
            return "", ""
        uid = str(user.get("id") or "").strip()
        if not uid:
            return "", ""
        live = self.get_live_streams([uid]).get(uid)
        if live:
            return _stream_game_fields(live)
        channel = self.get_channel(uid)
        if not channel:
            return "", ""
        return (
            str(channel.get("game_id") or "").strip(),
            str(channel.get("game_name") or "").strip(),
        )

    def get_videos_by_user(
        self,
        user_id: str,
        *,
        video_type: str = "archive",
        first: int = 100,
    ) -> list[dict[str, Any]]:
        """Helix VODs/highlights/uploads for a broadcaster. Max first=100."""
        uid = (user_id or "").strip()
        # Category-watch / drops rows use synthetic ids (cw:…, drops:…); Helix 400s on those.
        if not uid.isdigit():
            return []
        resp = self._session.get(
            "https://api.twitch.tv/helix/videos",
            headers=self._headers(),
            params={
                "user_id": uid,
                "type": video_type,
                "first": max(1, min(100, int(first))),
            },
            timeout=15,
        )
        resp.raise_for_status()
        return list(resp.json().get("data") or [])

    def get_videos_by_game(
        self,
        game_id: str,
        *,
        language: str | None = None,
        video_type: str = "archive",
        period: str = "month",
        first: int = 100,
    ) -> list[dict[str, Any]]:
        """Helix VODs for a category. Cap ~500 total when paging; one page here."""
        gid = (game_id or "").strip()
        if not gid:
            return []
        params: dict[str, str | int] = {
            "game_id": gid,
            "type": video_type,
            "period": period,
            "sort": "time",
            "first": max(1, min(100, int(first))),
        }
        if language:
            params["language"] = language.lower()
        resp = self._session.get(
            "https://api.twitch.tv/helix/videos",
            headers=self._headers(),
            params=params,
            timeout=15,
        )
        resp.raise_for_status()
        return list(resp.json().get("data") or [])

    def get_streams_by_game(
        self,
        game_id: str,
        *,
        language: str | None = None,
        first: int = 100,
    ) -> list[dict[str, Any]]:
        """Live streams in a category. Helix orders by viewer_count desc."""
        params: dict[str, str | int] = {
            "game_id": game_id,
            "first": max(1, min(100, first)),
        }
        if language:
            params["language"] = language.lower()
        resp = self._session.get(
            "https://api.twitch.tv/helix/streams",
            headers=self._headers(),
            params=params,
            timeout=15,
        )
        resp.raise_for_status()
        return list(resp.json().get("data") or [])

    def has_channel_schedule(self, broadcaster_id: str) -> bool:
        """True if the broadcaster has a Twitch stream schedule (404 = none)."""
        resp = self._session.get(
            "https://api.twitch.tv/helix/schedule",
            headers=self._headers(),
            params={"broadcaster_id": broadcaster_id, "first": 1},
            timeout=15,
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return True

    def get_channel_schedule(
        self,
        broadcaster_id: str,
        *,
        first: int = 25,
        start_time: str | None = None,
        stop_before: str | None = None,
        max_pages: int = 40,
    ) -> dict[str, Any]:
        """Schedule payload: upcoming segments (paginated) + vacation window.

        A single Helix page is at most 25 segments. Without pagination, adding a
        slot can push later days out of the first page and look like cancellations.

        When ``stop_before`` (UTC ISO) is set, stop paging once a segment's
        ``start_time`` is at or after that instant (segments are chronological).

        ``max_pages`` caps Helix pagination (1 = single page). Clear-all must use
        1 page per round: after full pagination, one recurring series can expand to
        ~1000 occurrence ids and clear would DELETE each sibling (mostly 404).
        """
        segments: list[dict[str, Any]] = []
        vacation: dict[str, Any] | None = None
        tz = "UTC"
        cursor: str | None = None
        page_size = max(1, min(25, int(first)))
        page_limit = max(1, min(40, int(max_pages)))
        stop_at: datetime | None = None
        if stop_before:
            try:
                stop_at = self._parse_schedule_time(str(stop_before))
            except ValueError:
                stop_at = None
        for _ in range(page_limit):
            params: dict[str, str | int] = {
                "broadcaster_id": broadcaster_id,
                "first": page_size,
            }
            if start_time:
                params["start_time"] = start_time
            if cursor:
                params["after"] = cursor
            resp = self._session.get(
                "https://api.twitch.tv/helix/schedule",
                headers=self._headers(),
                params=params,
                timeout=15,
            )
            if resp.status_code == 404:
                return {"segments": [], "vacation": None, "broadcaster_timezone": "UTC"}
            resp.raise_for_status()
            payload = resp.json() or {}
            data = payload.get("data") or {}
            if not isinstance(data, dict):
                data = {}
            reached_stop = False
            for seg in data.get("segments") or []:
                if not isinstance(seg, dict):
                    continue
                if stop_at is not None:
                    raw = seg.get("start_time") or ""
                    try:
                        if self._parse_schedule_time(str(raw)) >= stop_at:
                            reached_stop = True
                            break
                    except ValueError:
                        pass
                segments.append(seg)
            if vacation is None:
                vac = data.get("vacation")
                if isinstance(vac, dict):
                    vacation = vac
            page_tz = str(data.get("broadcaster_timezone") or "").strip()
            if page_tz:
                tz = page_tz
            if reached_stop:
                break
            cursor = (payload.get("pagination") or {}).get("cursor") or None
            if not cursor:
                break
        return {
            "segments": segments,
            "vacation": vacation,
            "broadcaster_timezone": tz or "UTC",
        }

    def get_schedule_segments(
        self,
        broadcaster_id: str,
        *,
        first: int = 20,
        start_time: str | None = None,
        stop_before: str | None = None,
        max_pages: int = 40,
    ) -> list[dict[str, Any]]:
        """Upcoming schedule segments; empty if no schedule."""
        return list(
            self.get_channel_schedule(
                broadcaster_id,
                first=first,
                start_time=start_time,
                stop_before=stop_before,
                max_pages=max_pages,
            ).get("segments")
            or []
        )

    @staticmethod
    def vacation_active(
        vacation: dict[str, Any] | None, *, now: datetime | None = None
    ) -> bool:
        """True when Twitch vacation window covers `now` (UTC)."""
        if not vacation:
            return False
        start_raw = vacation.get("start_time")
        end_raw = vacation.get("end_time")
        if not start_raw or not end_raw:
            return False
        try:
            start = TwitchClient._parse_schedule_time(str(start_raw))
            end = TwitchClient._parse_schedule_time(str(end_raw))
        except ValueError:
            return False
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return start <= current.astimezone(timezone.utc) <= end

    def update_schedule_vacation(
        self,
        user_access_token: str,
        broadcaster_id: str,
        *,
        enabled: bool,
        start_time: str | None = None,
        end_time: str | None = None,
        timezone: str | None = None,
    ) -> None:
        """Enable or disable Twitch schedule vacation mode."""
        body: dict[str, Any] = {"is_vacation_enabled": bool(enabled)}
        if enabled:
            if not start_time or not end_time or not timezone:
                raise ValueError("vacation requires start_time, end_time, timezone")
            body["vacation_start_time"] = start_time
            body["vacation_end_time"] = end_time
            body["timezone"] = timezone
        resp = self._session.patch(
            "https://api.twitch.tv/helix/schedule/settings",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
                "Content-Type": "application/json",
            },
            params={"broadcaster_id": broadcaster_id},
            json=body,
            timeout=15,
        )
        if not resp.ok:
            detail = resp.text
            try:
                err = resp.json()
                detail = err.get("message") or err.get("error") or detail
            except Exception:
                pass
            raise requests.HTTPError(
                f"{resp.status_code} Client Error: {detail} for url: {resp.url}",
                response=resp,
            )

    def delete_schedule_segment(
        self,
        user_access_token: str,
        broadcaster_id: str,
        segment_id: str,
    ) -> None:
        """Delete a schedule segment (entire series if recurring). Ignores 404."""
        resp = self._session.delete(
            "https://api.twitch.tv/helix/schedule/segment",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
            },
            params={"broadcaster_id": broadcaster_id, "id": segment_id},
            timeout=15,
        )
        if resp.status_code in (204, 404):
            return
        if not resp.ok:
            detail = resp.text
            try:
                err = resp.json()
                detail = err.get("message") or err.get("error") or detail
            except Exception:
                pass
            raise requests.HTTPError(
                f"{resp.status_code} Client Error: {detail} for url: {resp.url}",
                response=resp,
            )

    @staticmethod
    def _parse_schedule_time(value: str) -> datetime:
        raw = (value or "").strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @classmethod
    def overlapping_schedule_segment_ids(
        cls,
        segments: list[dict[str, Any]],
        *,
        start_time: str,
        duration: int,
    ) -> list[str]:
        """Segment ids whose time window overlaps [start, start+duration).

        Recurring series also match by weekday + time-of-day (Twitch overlap rule).
        """
        start = cls._parse_schedule_time(start_time)
        end = start + timedelta(minutes=max(1, int(duration)))
        new_tod0 = start.hour * 60 + start.minute
        new_tod1 = new_tod0 + max(1, int(duration))
        out: list[str] = []
        seen: set[str] = set()
        for seg in segments:
            sid = str(seg.get("id") or "")
            if not sid or sid in seen:
                continue
            ss = seg.get("start_time")
            if not ss:
                continue
            s0 = cls._parse_schedule_time(str(ss))
            ee = seg.get("end_time")
            e0 = (
                cls._parse_schedule_time(str(ee))
                if ee
                else s0 + timedelta(minutes=max(1, int(duration)))
            )
            absolute = start < e0 and s0 < end
            recurring_tod = False
            if seg.get("is_recurring") and s0.weekday() == start.weekday():
                tod0 = s0.hour * 60 + s0.minute
                tod1 = tod0 + max(1, int((e0 - s0).total_seconds() // 60) or duration)
                recurring_tod = new_tod0 < tod1 and tod0 < new_tod1
            if absolute or recurring_tod:
                seen.add(sid)
                out.append(sid)
        return out

    @classmethod
    def plan_overlap_resolutions(
        cls,
        segments: list[dict[str, Any]],
        *,
        start_time: str,
        duration: int,
    ) -> list[tuple[str, str, int | None]]:
        """How to clear room for [start, start+duration) without erasing later slots.

        Returns ``(segment_id, action, new_duration_or_None)``:
        - ``shorten`` — earlier neighbor ends at the new start
        - ``delete`` — same start time only (cannot coexist)

        Later neighbors are never deleted; callers must cap the new duration via
        ``cap_duration_before_later_segments``.
        """
        start = cls._parse_schedule_time(start_time)
        overlap_ids = set(
            cls.overlapping_schedule_segment_ids(
                segments, start_time=start_time, duration=duration
            )
        )
        out: list[tuple[str, str, int | None]] = []
        for seg in segments:
            sid = str(seg.get("id") or "")
            if not sid or sid not in overlap_ids:
                continue
            ss = seg.get("start_time")
            if not ss:
                continue
            s0 = cls._parse_schedule_time(str(ss))
            if s0 < start:
                minutes = max(1, int((start - s0).total_seconds() // 60))
                ee = seg.get("end_time")
                if ee:
                    try:
                        e0 = cls._parse_schedule_time(str(ee))
                        current = max(1, int((e0 - s0).total_seconds() // 60))
                        if minutes >= current:
                            continue
                    except ValueError:
                        pass
                out.append((sid, "shorten", minutes))
            elif s0 == start:
                out.append((sid, "delete", None))
        return out

    @classmethod
    def cap_duration_before_later_segments(
        cls,
        segments: list[dict[str, Any]],
        *,
        start_time: str,
        duration: int,
        exclude_ids: tuple[str, ...] | list[str] = (),
    ) -> int:
        """Cap duration so [start, start+dur) ends at the next later segment start."""
        start = cls._parse_schedule_time(start_time)
        chosen = max(1, int(duration))
        skipped = {str(x) for x in exclude_ids if x}
        for seg in segments:
            sid = str(seg.get("id") or "")
            if sid and sid in skipped:
                continue
            ss = seg.get("start_time")
            if not ss:
                continue
            try:
                s0 = cls._parse_schedule_time(str(ss))
            except ValueError:
                continue
            if s0 <= start:
                continue
            gap = int((s0 - start).total_seconds() // 60)
            if 0 < gap < chosen:
                chosen = gap
        return chosen

    def delete_overlapping_schedule_segments(
        self,
        user_access_token: str,
        broadcaster_id: str,
        *,
        start_time: str,
        duration: int = 120,
        exclude_ids: tuple[str, ...] | list[str] = (),
    ) -> int:
        """Resolve overlap for a create/update: shorten earlier, never erase later.

        Shortens earlier overlapping neighbors, deletes same-start only, and returns
        the duration to retry with (capped so the new window ends at the next later
        segment start). Later overlapping slots are kept.
        """
        day_start = self._parse_schedule_time(start_time).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        stop_before = (day_start + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = self.get_schedule_segments(
            broadcaster_id,
            first=25,
            start_time=day_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            stop_before=stop_before,
        )
        skipped = {str(x) for x in exclude_ids if x}
        for sid, action, new_duration in self.plan_overlap_resolutions(
            existing, start_time=start_time, duration=duration
        ):
            if sid in skipped:
                continue
            try:
                if action == "shorten" and new_duration is not None:
                    self.update_schedule_segment(
                        user_access_token,
                        broadcaster_id,
                        sid,
                        duration=new_duration,
                    )
                else:
                    self.delete_schedule_segment(
                        user_access_token, broadcaster_id, sid
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to %s overlapping schedule segment %s: %s",
                    action,
                    sid,
                    exc,
                )
        return self.cap_duration_before_later_segments(
            existing,
            start_time=start_time,
            duration=duration,
            exclude_ids=exclude_ids,
        )

    def clear_channel_schedule(
        self,
        user_access_token: str,
        broadcaster_id: str,
        *,
        max_rounds: int = 50,
    ) -> int:
        """Delete all upcoming schedule segments. Returns successful delete calls.

        One Helix page per round, then refetch: deleting a recurring segment removes
        the whole series (sibling occurrence ids 404). Do not paginate the full
        forward window first — a long recurring series can yield ~1000 ids.
        """
        deleted = 0
        for _ in range(max(1, max_rounds)):
            # max_pages=1: pre-pagination clear behavior (page → delete → refetch).
            segments = self.get_schedule_segments(
                broadcaster_id, first=25, max_pages=1
            )
            if not segments:
                break
            ids: list[str] = []
            recurring_ids: set[str] = set()
            seen: set[str] = set()
            for seg in segments:
                sid = str(seg.get("id") or "")
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                ids.append(sid)
                if seg.get("is_recurring"):
                    recurring_ids.add(sid)
            if not ids:
                break
            progress = False
            for sid in ids:
                try:
                    self.delete_schedule_segment(
                        user_access_token, broadcaster_id, sid
                    )
                    deleted += 1
                    progress = True
                    # Whole series is gone — skip sibling occurrence ids on this page.
                    if sid in recurring_ids:
                        break
                except Exception as exc:
                    logger.warning(
                        "Failed to delete schedule segment %s: %s", sid, exc
                    )
            if not progress:
                break
        return deleted

    def clear_schedule_for_day(
        self,
        user_access_token: str,
        broadcaster_id: str,
        *,
        start_time: str,
        duration: int = 1440,
        max_rounds: int = 50,
    ) -> int:
        """Delete existing schedule segments overlapping a single local day.

        `start_time` must be the day start (00:00) in schedule time converted to UTC
        in Helix ISO format (e.g. `YYYY-MM-DDT00:00:00Z`).
        """
        deleted = 0
        day_start_dt = self._parse_schedule_time(start_time)
        day_start = day_start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        stop_before = (
            day_start_dt + timedelta(minutes=max(1, int(duration)) + 1)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        for _ in range(max(1, max_rounds)):
            segments = self.get_schedule_segments(
                broadcaster_id,
                first=25,
                start_time=day_start,
                stop_before=stop_before,
            )
            if not segments:
                break
            ids = self.overlapping_schedule_segment_ids(
                segments, start_time=day_start, duration=duration
            )
            if not ids:
                break
            progress = False
            for sid in ids:
                try:
                    self.delete_schedule_segment(user_access_token, broadcaster_id, sid)
                    deleted += 1
                    progress = True
                except Exception as exc:
                    logger.warning(
                        "Failed to delete schedule segment %s (day clear): %s", sid, exc
                    )
            if not progress:
                break
        return deleted

    def validate_user_token(self, user_access_token: str) -> dict[str, Any]:
        """Validate a user access token; returns Twitch payload (scopes, user_id, …)."""
        resp = self._session.get(
            "https://id.twitch.tv/oauth2/validate",
            headers={"Authorization": f"OAuth {user_access_token}"},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def token_has_scope(self, user_access_token: str, scope: str) -> bool:
        try:
            info = self.validate_user_token(user_access_token)
        except Exception:
            return False
        scopes = info.get("scopes") or []
        return scope in scopes

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        scopes: str | None = None,
        force_verify: bool = False,
    ) -> str:
        params: dict[str, str] = {
            "client_id": TWITCH_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": BOT_TWITCH_OAUTH_SCOPES if scopes is None else scopes,
            "state": state,
        }
        if force_verify:
            # Re-consent so newly requested scopes (e.g. followers) are granted.
            params["force_verify"] = "true"
        return "https://id.twitch.tv/oauth2/authorize?" + urlencode(params)

    def exchange_code(self, code: str, *, redirect_uri: str) -> dict[str, Any]:
        resp = self._session.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": TWITCH_CLIENT_ID,
                "client_secret": TWITCH_CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def refresh_user_token(self, refresh_token: str) -> dict[str, Any]:
        resp = self._session.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": TWITCH_CLIENT_ID,
                "client_secret": TWITCH_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def get_token_user(self, user_access_token: str) -> dict[str, Any] | None:
        resp = self._session.get(
            "https://api.twitch.tv/helix/users",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
            },
            timeout=15,
        )
        resp.raise_for_status()
        users = resp.json().get("data", [])
        return users[0] if users else None

    def create_clip_from_vod(
        self,
        user_access_token: str,
        *,
        editor_id: str,
        broadcaster_id: str,
        vod_id: str,
        vod_offset: int,
        title: str,
        duration: float = 30.0,
    ) -> dict[str, Any]:
        """Helix Create Clip From VOD (POST /helix/videos/clips).

        Requires channel:manage:clips (broadcaster) or editor:manage:clips.
        vod_offset is the end second of the clip; start = vod_offset - duration.
        """
        dur = max(5.0, min(60.0, float(duration)))
        offset = max(int(dur), int(vod_offset))
        params = {
            "editor_id": str(editor_id).strip(),
            "broadcaster_id": str(broadcaster_id).strip(),
            "vod_id": str(vod_id).strip(),
            "vod_offset": str(offset),
            "duration": f"{dur:.1f}",
            "title": (title or "Clip")[:100],
        }
        resp = self._session.post(
            "https://api.twitch.tv/helix/videos/clips",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
            },
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        return data[0] if data else {}

    def get_clips_by_ids(self, clip_ids: list[str]) -> list[dict[str, Any]]:
        """Helix Get Clips by clip id (up to 100 per request)."""
        ids = [str(c).strip() for c in clip_ids if str(c or "").strip()]
        if not ids:
            return []
        out: list[dict[str, Any]] = []
        for i in range(0, len(ids), 100):
            chunk = ids[i : i + 100]
            resp = self._session.get(
                "https://api.twitch.tv/helix/clips",
                headers=self._headers(),
                params=[("id", cid) for cid in chunk],
                timeout=15,
            )
            resp.raise_for_status()
            out.extend(list(resp.json().get("data") or []))
        return out

    def get_clips_for_video(
        self,
        broadcaster_id: str,
        video_id: str,
        *,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        max_pages_per_window: int = 5,
    ) -> list[dict[str, Any]]:
        """Helix Get Clips for a broadcaster, filtered to ``video_id``.

        Helix caps ``started_at``…``ended_at`` at about one week, so longer
        ranges are walked in weekly windows. Without dates, one undated query
        (recent top clips) is used as a fallback.
        """
        bid = str(broadcaster_id or "").strip()
        vid = str(video_id or "").strip()
        if not bid.isdigit() or not vid:
            return []
        end = ended_at or datetime.now(timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)

        def _page(
            *,
            start: datetime | None,
            stop: datetime | None,
        ) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(max(1, int(max_pages_per_window))):
                params: dict[str, str] = {
                    "broadcaster_id": bid,
                    "first": "100",
                }
                if start is not None:
                    params["started_at"] = start.astimezone(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                if stop is not None:
                    params["ended_at"] = stop.astimezone(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                if cursor:
                    params["after"] = cursor
                resp = self._session.get(
                    "https://api.twitch.tv/helix/clips",
                    headers=self._headers(),
                    params=params,
                    timeout=15,
                )
                resp.raise_for_status()
                payload = resp.json() or {}
                rows.extend(list(payload.get("data") or []))
                cursor = (payload.get("pagination") or {}).get("cursor") or None
                if not cursor:
                    break
            return rows

        collected: list[dict[str, Any]] = []
        if started_at is None:
            collected.extend(_page(start=None, stop=None))
        else:
            start = started_at
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if start > end:
                start = end - timedelta(days=1)
            window = start
            # Cap windows so a very old VOD cannot spin Helix forever.
            for _ in range(52):
                if window >= end:
                    break
                stop = min(window + timedelta(days=7), end)
                collected.extend(_page(start=window, stop=stop))
                window = stop

        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in collected:
            if str(row.get("video_id") or "").strip() != vid:
                continue
            cid = str(row.get("id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            out.append(row)
        return out

    def get_top_clips_for_broadcaster(
        self,
        broadcaster_id: str,
        *,
        started_at: datetime,
        ended_at: datetime | None = None,
        max_pages_per_window: int = 5,
    ) -> list[dict[str, Any]]:
        """Helix Get Clips for a broadcaster in a time range (weekly windows).

        Returns unique clips sorted by ``view_count`` descending.
        """
        bid = str(broadcaster_id or "").strip()
        if not bid.isdigit():
            return []
        end = ended_at or datetime.now(timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        start = started_at
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if start > end:
            start = end - timedelta(days=1)

        def _page(*, win_start: datetime, win_stop: datetime) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(max(1, int(max_pages_per_window))):
                params: dict[str, str] = {
                    "broadcaster_id": bid,
                    "first": "100",
                    "started_at": win_start.astimezone(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "ended_at": win_stop.astimezone(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                }
                if cursor:
                    params["after"] = cursor
                resp = self._session.get(
                    "https://api.twitch.tv/helix/clips",
                    headers=self._headers(),
                    params=params,
                    timeout=15,
                )
                resp.raise_for_status()
                payload = resp.json() or {}
                rows.extend(list(payload.get("data") or []))
                cursor = (payload.get("pagination") or {}).get("cursor") or None
                if not cursor:
                    break
            return rows

        collected: list[dict[str, Any]] = []
        window = start
        for _ in range(52):
            if window >= end:
                break
            stop = min(window + timedelta(days=7), end)
            collected.extend(_page(win_start=window, win_stop=stop))
            window = stop

        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in collected:
            cid = str(row.get("id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            out.append(row)

        def _views(row: dict[str, Any]) -> int:
            try:
                return int(row.get("view_count") or 0)
            except (TypeError, ValueError):
                return 0

        out.sort(key=lambda r: (-_views(r), str(r.get("id") or "")))
        return out

    def send_chat_message(
        self,
        user_access_token: str,
        *,
        broadcaster_id: str,
        sender_id: str,
        message: str,
    ) -> dict[str, Any]:
        """Send a chat message as the authorized user (Helix)."""
        resp = self._session.post(
            "https://api.twitch.tv/helix/chat/messages",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
                "Content-Type": "application/json",
            },
            json={
                "broadcaster_id": str(broadcaster_id),
                "sender_id": str(sender_id),
                "message": message,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        return data[0] if data else {}

    def create_whisper_eventsub(
        self,
        *,
        user_id: str,
        callback: str,
        secret: str,
    ) -> str:
        """Subscribe to user.whisper.message; returns EventSub id.

        Webhook transport must use an app access token. The user in
        condition.user_id must already have authorized user:read:whispers.
        """
        body = {
            "type": "user.whisper.message",
            "version": "1",
            "condition": {"user_id": str(user_id)},
            "transport": {
                "method": "webhook",
                "callback": callback,
                "secret": secret,
            },
        }
        headers = {**self._headers(), "Content-Type": "application/json"}
        resp = self._session.post(
            "https://api.twitch.tv/helix/eventsub/subscriptions",
            headers=headers,
            json=body,
            timeout=20,
        )
        if resp.status_code == 409:
            existing = self.find_whisper_eventsub_id(str(user_id))
            if existing:
                return existing
            try:
                eid = str((resp.json() or {}).get("id") or "")
            except Exception:
                eid = ""
            if eid:
                return eid
        if not resp.ok:
            logger.warning(
                "Create whisper EventSub failed: %s %s",
                resp.status_code,
                (resp.text or "")[:300],
            )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            raise RuntimeError("eventsub_empty")
        return str(rows[0]["id"])

    def find_whisper_eventsub_id(self, twitch_user_id: str) -> str:
        cursor: str | None = None
        target = str(twitch_user_id)
        while True:
            params: dict[str, str] = {
                "type": "user.whisper.message",
                "first": "100",
            }
            if cursor:
                params["after"] = cursor
            resp = self._session.get(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers=self._headers(),
                params=params,
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            for row in payload.get("data") or []:
                if not isinstance(row, dict):
                    continue
                cond = row.get("condition") or {}
                if not isinstance(cond, dict):
                    continue
                if str(cond.get("user_id") or "") != target:
                    continue
                status = str(row.get("status") or "")
                if status in (
                    "enabled",
                    "webhook_callback_verification_pending",
                ):
                    return str(row.get("id") or "")
            cursor = (payload.get("pagination") or {}).get("cursor") or None
            if not cursor:
                return ""

    def create_guest_star_eventsub(
        self,
        *,
        broadcaster_id: str,
        moderator_id: str,
        callback: str,
        secret: str,
        event_type: str = "channel.guest_star_guest.update",
    ) -> str:
        """Subscribe to Guest Star EventSub (beta); returns subscription id.

        Webhook transport uses an app access token. The user in
        moderator_id must already have authorized channel:read:guest_star
        (or manage / moderator:read:guest_star).
        """
        body = {
            "type": event_type,
            "version": "beta",
            "condition": {
                "broadcaster_user_id": str(broadcaster_id),
                "moderator_user_id": str(moderator_id),
            },
            "transport": {
                "method": "webhook",
                "callback": callback,
                "secret": secret,
            },
        }
        headers = {**self._headers(), "Content-Type": "application/json"}
        resp = self._session.post(
            "https://api.twitch.tv/helix/eventsub/subscriptions",
            headers=headers,
            json=body,
            timeout=20,
        )
        if resp.status_code == 409:
            existing = self.find_guest_star_eventsub_id(
                str(broadcaster_id),
                moderator_id=str(moderator_id),
                event_type=event_type,
            )
            if existing:
                return existing
            try:
                eid = str((resp.json() or {}).get("id") or "")
            except Exception:
                eid = ""
            if eid:
                return eid
        if not resp.ok:
            logger.warning(
                "Create Guest Star EventSub failed: %s %s",
                resp.status_code,
                (resp.text or "")[:300],
            )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            raise RuntimeError("eventsub_empty")
        return str(rows[0]["id"])

    def find_guest_star_eventsub_id(
        self,
        broadcaster_id: str,
        *,
        moderator_id: str = "",
        event_type: str = "channel.guest_star_guest.update",
    ) -> str:
        cursor: str | None = None
        target_b = str(broadcaster_id)
        target_m = str(moderator_id or "")
        while True:
            params: dict[str, str] = {
                "type": event_type,
                "first": "100",
            }
            if cursor:
                params["after"] = cursor
            resp = self._session.get(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers=self._headers(),
                params=params,
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            for row in payload.get("data") or []:
                if not isinstance(row, dict):
                    continue
                cond = row.get("condition") or {}
                if not isinstance(cond, dict):
                    continue
                if str(cond.get("broadcaster_user_id") or "") != target_b:
                    continue
                if target_m and str(cond.get("moderator_user_id") or "") != target_m:
                    continue
                status = str(row.get("status") or "")
                if status in (
                    "enabled",
                    "webhook_callback_verification_pending",
                ):
                    return str(row.get("id") or "")
            cursor = (payload.get("pagination") or {}).get("cursor") or None
            if not cursor:
                return ""

    def create_channel_follow_eventsub(
        self,
        *,
        broadcaster_id: str,
        moderator_id: str,
        callback: str,
        secret: str,
    ) -> str:
        """Subscribe to channel.follow v2; returns subscription id.

        Webhook transport uses an app access token. moderator_id must already
        have authorized moderator:read:followers (broadcaster is enough).
        """
        body = {
            "type": "channel.follow",
            "version": "2",
            "condition": {
                "broadcaster_user_id": str(broadcaster_id),
                "moderator_user_id": str(moderator_id),
            },
            "transport": {
                "method": "webhook",
                "callback": callback,
                "secret": secret,
            },
        }
        headers = {**self._headers(), "Content-Type": "application/json"}
        resp = self._session.post(
            "https://api.twitch.tv/helix/eventsub/subscriptions",
            headers=headers,
            json=body,
            timeout=20,
        )
        if resp.status_code == 409:
            existing = self.find_channel_follow_eventsub_id(
                str(broadcaster_id),
                moderator_id=str(moderator_id),
            )
            if existing:
                return existing
            try:
                eid = str((resp.json() or {}).get("id") or "")
            except Exception:
                eid = ""
            if eid:
                return eid
        if not resp.ok:
            logger.warning(
                "Create channel.follow EventSub failed: %s %s",
                resp.status_code,
                (resp.text or "")[:300],
            )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            raise RuntimeError("eventsub_empty")
        return str(rows[0]["id"])

    def find_channel_follow_eventsub_id(
        self,
        broadcaster_id: str,
        *,
        moderator_id: str = "",
    ) -> str:
        cursor: str | None = None
        target_b = str(broadcaster_id)
        target_m = str(moderator_id or "")
        while True:
            params: dict[str, str] = {
                "type": "channel.follow",
                "first": "100",
            }
            if cursor:
                params["after"] = cursor
            resp = self._session.get(
                "https://api.twitch.tv/helix/eventsub/subscriptions",
                headers=self._headers(),
                params=params,
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            for row in payload.get("data") or []:
                if not isinstance(row, dict):
                    continue
                cond = row.get("condition") or {}
                if not isinstance(cond, dict):
                    continue
                if str(cond.get("broadcaster_user_id") or "") != target_b:
                    continue
                if target_m and str(cond.get("moderator_user_id") or "") != target_m:
                    continue
                status = str(row.get("status") or "")
                if status in (
                    "enabled",
                    "webhook_callback_verification_pending",
                ):
                    return str(row.get("id") or "")
            cursor = (payload.get("pagination") or {}).get("cursor") or None
            if not cursor:
                return ""

    def delete_eventsub_subscription(self, subscription_id: str) -> None:
        if not subscription_id:
            return
        resp = self._session.delete(
            "https://api.twitch.tv/helix/eventsub/subscriptions",
            headers=self._headers(),
            params={"id": subscription_id},
            timeout=15,
        )
        if resp.status_code in (404, 204):
            return
        resp.raise_for_status()

    def check_user_subscription(
        self,
        user_access_token: str,
        *,
        broadcaster_id: str,
        user_id: str,
    ) -> bool:
        """True if user_id has an active paid Twitch sub to broadcaster_id."""
        resp = self._session.get(
            "https://api.twitch.tv/helix/subscriptions/user",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
            },
            params={"broadcaster_id": broadcaster_id, "user_id": user_id},
            timeout=15,
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return bool(resp.json().get("data"))

    def get_followed_channels(
        self, user_access_token: str, user_id: str
    ) -> list[dict[str, Any]]:
        headers = {
            "Client-ID": TWITCH_CLIENT_ID,
            "Authorization": f"Bearer {user_access_token}",
        }
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {"user_id": user_id, "first": 100}
            if cursor:
                params["after"] = cursor
            resp = self._session.get(
                "https://api.twitch.tv/helix/channels/followed",
                headers=headers,
                params=params,
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
            out.extend(payload.get("data") or [])
            cursor = (payload.get("pagination") or {}).get("cursor")
            if not cursor:
                break
        return out

    def get_channel_followers(
        self, user_access_token: str, broadcaster_id: str
    ) -> list[dict[str, Any]]:
        """Followers of a channel. Needs moderator:read:followers (broadcaster OK)."""
        headers = {
            "Client-ID": TWITCH_CLIENT_ID,
            "Authorization": f"Bearer {user_access_token}",
        }
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {
                "broadcaster_id": broadcaster_id,
                "first": 100,
            }
            if cursor:
                params["after"] = cursor
            resp = self._session.get(
                "https://api.twitch.tv/helix/channels/followers",
                headers=headers,
                params=params,
                timeout=30,
            )
            resp.raise_for_status()
            payload = resp.json()
            out.extend(payload.get("data") or [])
            cursor = (payload.get("pagination") or {}).get("cursor")
            if not cursor:
                break
        return out

    def search_categories(
        self, query: str, *, first: int = 1, max_pages: int = 1
    ) -> list[dict[str, Any]]:
        """Search Twitch categories/games by name. Returns list of {id, name, ...}.

        ``first`` is the total cap (Helix page size ≤100). ``max_pages`` allows
        cursor pagination when the caller wants more than one page.
        """
        from search_normalize import helix_search_queries

        queries = helix_search_queries(query)
        if not queries:
            return []
        want = max(1, min(100, int(first)))
        pages = max(1, min(5, int(max_pages)))
        for q in queries:
            out: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(pages):
                page_size = min(100, want - len(out))
                if page_size <= 0:
                    break
                params: dict[str, str | int] = {"query": q, "first": page_size}
                if cursor:
                    params["after"] = cursor
                resp = self._session.get(
                    "https://api.twitch.tv/helix/search/categories",
                    headers=self._headers(),
                    params=params,
                    timeout=15,
                )
                resp.raise_for_status()
                payload = resp.json()
                batch = payload.get("data") or []
                out.extend(batch)
                cursor = (payload.get("pagination") or {}).get("cursor") or None
                if not cursor or not batch:
                    break
            if out:
                return out[:want]
        return []

    def get_games(self, game_ids: list[str]) -> list[dict[str, Any]]:
        ids = [str(i).strip() for i in game_ids if str(i).strip()]
        if not ids:
            return []
        resp = self._session.get(
            "https://api.twitch.tv/helix/games",
            headers=self._headers(),
            params=[("id", i) for i in ids[:100]],
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json().get("data") or []

    def resolve_igdb_cover_by_game_name(self, game_name: str) -> str | None:
        """Local IGDB dump cover by game title (RGG Land / free-text). Soft-fail."""
        from igdb_dumps import igdb_image_url
        import rgg_land as rgg

        name = rgg.normalize_rgg_game_title(game_name)
        if not name:
            return None
        db = self._igdb_db
        if db is None:
            return None
        try:
            hits = db.igdb_search_games_by_name(name, limit=5)
        except Exception:
            logger.exception("IGDB name cover search failed for %s", name[:64])
            return None
        if not hits:
            return None
        want = name.casefold()
        exact = [
            h
            for h in hits
            if str(h.get("name") or "").strip().casefold() == want
        ]
        pick = exact[0] if exact else hits[0]
        try:
            gid = int(pick.get("id") or 0)
        except (TypeError, ValueError):
            return None
        if gid <= 0:
            return None
        try:
            image_id = db.igdb_cover_image_id_for_game(gid)
        except Exception:
            logger.exception("IGDB cover by game_id failed id=%s", gid)
            return None
        if not image_id:
            return None
        url = igdb_image_url(image_id)
        return url or None

    def resolve_box_art_url(
        self,
        *,
        game_id: str = "",
        game_name: str = "",
        width: int = BOX_ART_WIDTH,
        height: int = BOX_ART_HEIGHT,
    ) -> str | None:
        from igdb_dumps import igdb_image_url

        gid = str(game_id or "").strip()
        # Prefer IGDB cover/artwork from local dumps when available.
        if gid and self._igdb_db is not None:
            try:
                image_id = self._igdb_db.igdb_cover_image_id_for_twitch(gid)
            except Exception:
                logger.exception("IGDB local cover lookup failed for %s", gid)
                image_id = None
            if image_id:
                return igdb_image_url(image_id)
        if gid:
            try:
                rows = self.get_games([gid])
                if rows:
                    tpl = str(rows[0].get("box_art_url") or "").strip()
                    if tpl:
                        return format_box_art_url(tpl, width=width, height=height)
            except Exception:
                logger.exception("Helix games lookup failed for %s", gid)
            # Stream/segment already has game_id — don't drop the cover if Helix blips.
            return box_art_cdn_url(gid, width=width, height=height)
        name = str(game_name or "").strip()
        if not name or name == "—":
            return None
        try:
            found = self.search_categories(name, first=10)
        except Exception:
            logger.exception("Twitch category search failed for %s", name)
            return None
        if not found:
            return None
        want = name.casefold()
        exact = [
            c
            for c in found
            if str(c.get("name") or "").strip().casefold() == want
        ]
        pick = exact[0] if exact else found[0]
        cid = str(pick.get("id") or "").strip()
        if cid and self._igdb_db is not None:
            try:
                image_id = self._igdb_db.igdb_cover_image_id_for_twitch(cid)
            except Exception:
                logger.exception("IGDB local cover lookup failed for name=%s", name)
                image_id = None
            if image_id:
                return igdb_image_url(image_id)
        tpl = str(pick.get("box_art_url") or "").strip()
        if tpl:
            return format_box_art_url(tpl, width=width, height=height)
        if cid:
            return box_art_cdn_url(cid, width=width, height=height)
        return None

    @staticmethod
    def _schedule_error_detail(exc: BaseException) -> str:
        resp = getattr(exc, "response", None)
        detail = ""
        if resp is not None:
            try:
                detail = (resp.json() or {}).get("message") or ""
            except Exception:
                detail = resp.text or ""
        return (detail or str(exc)).lower()

    @classmethod
    def is_one_off_schedule_forbidden(cls, exc: BaseException) -> bool:
        """True when Twitch rejects non-recurring segments (non Partner/Affiliate)."""
        return "single segment creation not authorized" in cls._schedule_error_detail(exc)

    @classmethod
    def is_overlapping_schedule(cls, exc: BaseException) -> bool:
        """True when Twitch rejects a segment that overlaps an existing one."""
        detail = cls._schedule_error_detail(exc)
        if "overlapping segment" in detail:
            return True
        if "overlap" in detail and "segment" in detail:
            return True
        # Helix sometimes says "conflicts" instead of "overlapping segment".
        if "conflict" in detail and "segment" in detail:
            return True
        return False

    @classmethod
    def is_recurring_start_forbidden(cls, exc: BaseException) -> bool:
        """True when Twitch rejects PATCH start_time on a recurring segment.

        Keep this narrow (FirstOccurrenceDate / can't-set phrasing only). Broader
        ``start`` + ``recurring`` matches false-positive on overlap/conflict copy
        and blocks the create→weekly-recurring fallback for non-affiliates.
        """
        detail = cls._schedule_error_detail(exc)
        if "firstoccurrencedate" in detail:
            return True
        if "can't set" in detail and "recurring" in detail:
            return True
        if "cannot set" in detail and "recurring" in detail:
            return True
        return False

    def create_schedule_segment(
        self,
        user_access_token: str,
        broadcaster_id: str,
        *,
        start_time: str,
        timezone: str,
        duration: int = 120,
        title: str = "",
        category_id: str = "",
        is_recurring: bool = False,
    ) -> dict[str, Any]:
        """Create a schedule segment. Raises on error."""
        # Twitch requires duration as a string and timezone in IANA form.
        body: dict[str, Any] = {
            "start_time": start_time,
            "timezone": timezone,
            "duration": str(duration),
            "is_recurring": is_recurring,
        }
        if title:
            body["title"] = title[:140]
        if category_id:
            body["category_id"] = category_id
        resp = self._session.post(
            "https://api.twitch.tv/helix/schedule/segment",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
                "Content-Type": "application/json",
            },
            params={"broadcaster_id": broadcaster_id},
            json=body,
            timeout=15,
        )
        if not resp.ok:
            detail = resp.text
            try:
                err = resp.json()
                detail = err.get("message") or err.get("error") or detail
            except Exception:
                pass
            raise requests.HTTPError(
                f"{resp.status_code} Client Error: {detail} for url: {resp.url}",
                response=resp,
            )
        return resp.json()

    def update_schedule_segment(
        self,
        user_access_token: str,
        broadcaster_id: str,
        segment_id: str,
        *,
        start_time: str = "",
        timezone: str = "",
        duration: int | None = None,
        title: str | None = None,
        category_id: str | None = None,
        is_canceled: bool | None = None,
    ) -> dict[str, Any]:
        """Update a schedule segment. Raises on error.

        ``is_canceled=True`` matches Twitch Creator Dashboard «Skip» for that
        occurrence (for recurring series, Helix cancels the next upcoming
        occurrence when the given id is that occurrence).
        """
        body: dict[str, Any] = {}
        if start_time:
            body["start_time"] = start_time
        if timezone:
            body["timezone"] = timezone
        if duration is not None:
            body["duration"] = str(max(1, int(duration)))
        if title is not None:
            body["title"] = title[:140]
        if category_id:
            body["category_id"] = category_id
        if is_canceled is not None:
            body["is_canceled"] = bool(is_canceled)
        resp = self._session.patch(
            "https://api.twitch.tv/helix/schedule/segment",
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Authorization": f"Bearer {user_access_token}",
                "Content-Type": "application/json",
            },
            params={"broadcaster_id": broadcaster_id, "id": segment_id},
            json=body,
            timeout=15,
        )
        if not resp.ok:
            detail = resp.text
            try:
                err = resp.json()
                detail = err.get("message") or err.get("error") or detail
            except Exception:
                pass
            raise requests.HTTPError(
                f"{resp.status_code} Client Error: {detail} for url: {resp.url}",
                response=resp,
            )
        return resp.json()

    def update_schedule_segment_with_overlap_replace(
        self,
        user_access_token: str,
        broadcaster_id: str,
        segment_id: str,
        *,
        start_time: str,
        timezone: str,
        duration: int = 120,
        title: str = "",
        category_id: str = "",
        prefer_recurring: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Replace a segment via delete + create (Helix-safe start_time change).

        Twitch forbids PATCH ``start_time`` on recurring segments (FirstOccurrenceDate)
        and only partners/affiliates may change start_time on one-off segments.
        Delete + create with the one-off→recurring fallback covers non-affiliates.
        Returns (response_json, used_recurring_create).
        """
        self.delete_schedule_segment(user_access_token, broadcaster_id, segment_id)
        return self.create_schedule_segment_with_fallback(
            user_access_token,
            broadcaster_id,
            start_time=start_time,
            timezone=timezone,
            duration=duration,
            title=title,
            category_id=category_id,
            # After removing a recurring series, skip a doomed one-off attempt when
            # the batch already knows weekly slots are required.
            prefer_recurring=prefer_recurring,
        )

    def create_schedule_segment_with_fallback(
        self,
        user_access_token: str,
        broadcaster_id: str,
        *,
        start_time: str,
        timezone: str,
        duration: int = 120,
        title: str = "",
        category_id: str = "",
        prefer_recurring: bool = False,
        replace_overlap: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        """Create one-off segment; on Partner/Affiliate restriction retry as recurring.

        Returns (response_json, used_recurring). If prefer_recurring is True, skips
        the one-off attempt (sticky after first fallback in a batch).
        On overlap, shortens earlier neighbors / caps this duration and retries once
        when replace_overlap (later neighbors are kept).
        """
        kwargs = dict(
            user_access_token=user_access_token,
            broadcaster_id=broadcaster_id,
            start_time=start_time,
            timezone=timezone,
            duration=duration,
            title=title,
            category_id=category_id,
        )

        def _create(recurring: bool) -> dict[str, Any]:
            try:
                return self.create_schedule_segment(**kwargs, is_recurring=recurring)
            except Exception as exc:
                if not replace_overlap or not self.is_overlapping_schedule(exc):
                    raise
                capped = self.delete_overlapping_schedule_segments(
                    user_access_token,
                    broadcaster_id,
                    start_time=start_time,
                    duration=int(kwargs["duration"]),
                )
                kwargs["duration"] = capped
                return self.create_schedule_segment(**kwargs, is_recurring=recurring)

        if prefer_recurring:
            return _create(True), True
        try:
            return _create(False), False
        except Exception as exc:
            if not self.is_one_off_schedule_forbidden(exc):
                raise
            return _create(True), True

    def _igdb_headers(self) -> dict[str, str]:
        return {
            "Client-ID": TWITCH_CLIENT_ID,
            "Authorization": f"Bearer {self._ensure_token()}",
            "Accept": "application/json",
        }

    def _igdb_api(self, endpoint: str, body: str) -> list[Any]:
        """POST Apicalypse body to api.igdb.com/v4/{endpoint}."""
        ep = (endpoint or "").strip().strip("/")
        if not ep:
            return []
        resp = self._session.post(
            f"https://api.igdb.com/v4/{ep}",
            data=(body or "").encode("utf-8"),
            headers={
                **self._igdb_headers(),
                "Content-Type": "text/plain",
            },
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    @staticmethod
    def _apicalypse_str(value: str) -> str:
        return (value or "").replace("\\", "\\\\").replace('"', '\\"')

    @staticmethod
    def _igdb_slug_from_query(query: str) -> str | None:
        text = (query or "").strip()
        if not text:
            return None
        m = re.search(
            r"(?:https?://)?(?:www\.)?igdb\.com/games/([a-z0-9][a-z0-9-]*)",
            text,
            re.I,
        )
        if m:
            return m.group(1).lower()
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", text, re.I):
            return text.lower()
        return None

    def igdb_search_games_live(
        self, query: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Live IGDB games search (dump miss fallback). Shape matches local hits."""
        lim = max(1, min(20, int(limit)))
        q = (query or "").strip()
        if not q:
            return []
        fields = (
            "fields id,name,slug,summary,first_release_date,"
            "cover.id,cover.image_id;"
        )
        rows: list[Any] = []
        slug = self._igdb_slug_from_query(q)
        if slug:
            body = (
                f'{fields} where slug = "{self._apicalypse_str(slug)}"; limit 1;'
            )
            rows = self._igdb_api("games", body)
        if not rows:
            # Strip URL noise so search "https://…/games/foo" is not literal.
            search_q = q
            if slug and "igdb.com/games/" in q.lower():
                search_q = slug.replace("-", " ")
            body = (
                f'{fields} search "{self._apicalypse_str(search_q)}"; '
                f"limit {lim};"
            )
            rows = self._igdb_api("games", body)
        out: list[dict[str, Any]] = []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            try:
                gid = int(raw.get("id") or 0)
            except (TypeError, ValueError):
                gid = 0
            name = str(raw.get("name") or "").strip()
            if gid <= 0 or not name:
                continue
            cover = raw.get("cover")
            cover_id: int | None = None
            cover_image_id: str | None = None
            if isinstance(cover, dict):
                try:
                    cover_id = int(cover["id"]) if cover.get("id") is not None else None
                except (TypeError, ValueError):
                    cover_id = None
                cover_image_id = str(cover.get("image_id") or "").strip() or None
            elif cover is not None:
                try:
                    cover_id = int(cover)
                except (TypeError, ValueError):
                    cover_id = None
            frd = raw.get("first_release_date")
            try:
                first_release = int(frd) if frd is not None else None
            except (TypeError, ValueError):
                first_release = None
            out.append(
                {
                    "id": gid,
                    "name": name,
                    "slug": str(raw.get("slug") or "").strip() or None,
                    "summary": str(raw.get("summary") or "").strip(),
                    "first_release_date": first_release,
                    "cover_id": cover_id,
                    "cover_image_id": cover_image_id,
                }
            )
            if len(out) >= lim:
                break
        return out

    def search_igdb_games(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """Local dump search first; live API only when the dump has no hits."""
        lim = max(1, min(100, int(limit)))
        db = self._igdb_db
        if db is not None:
            try:
                local = db.igdb_search_games_by_name(query, limit=lim)
            except Exception:
                logger.exception("IGDB local game search failed")
                local = []
            if local:
                return local
        try:
            live = self.igdb_search_games_live(query, limit=min(lim, 20))
        except Exception:
            logger.exception("IGDB live game search failed q=%r", (query or "")[:80])
            return []
        if live and db is not None:
            try:
                db.igdb_upsert_api_games(live)
            except Exception:
                logger.exception("IGDB API game upsert failed")
        return live

    def igdb_ensure_release_dates(self, game_id: int) -> list[dict[str, Any]]:
        """Local release_dates, or live fetch + cache when the dump row is missing."""
        gid = int(game_id or 0)
        if gid <= 0:
            return []
        db = self._igdb_db
        if db is not None:
            try:
                local = db.igdb_release_dates_for_game(gid)
            except Exception:
                logger.exception("IGDB local release_dates failed game_id=%s", gid)
                local = []
            if local:
                return local
        try:
            body = (
                "fields id,game,platform,date,human,platform.name; "
                f"where game = {gid} & date != null; "
                "sort date asc; limit 100;"
            )
            rows = self._igdb_api("release_dates", body)
        except Exception:
            logger.exception("IGDB live release_dates failed game_id=%s", gid)
            return []
        payload: list[dict[str, Any]] = []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            try:
                rid = int(raw.get("id") or 0)
                date = int(raw["date"]) if raw.get("date") is not None else None
            except (TypeError, ValueError, KeyError):
                continue
            if rid <= 0 or date is None:
                continue
            plat = raw.get("platform")
            platform_id = 0
            platform_name = ""
            if isinstance(plat, dict):
                try:
                    platform_id = int(plat.get("id") or 0)
                except (TypeError, ValueError):
                    platform_id = 0
                platform_name = str(plat.get("name") or "").strip()
            elif plat is not None:
                try:
                    platform_id = int(plat)
                except (TypeError, ValueError):
                    platform_id = 0
            payload.append(
                {
                    "id": rid,
                    "game_id": gid,
                    "platform_id": platform_id,
                    "date": date,
                    "human": str(raw.get("human") or "").strip(),
                    "platform_name": platform_name,
                }
            )
        if payload and db is not None:
            try:
                db.igdb_upsert_api_release_dates(payload)
                return db.igdb_release_dates_for_game(gid)
            except Exception:
                logger.exception("IGDB API release_dates upsert failed game_id=%s", gid)
        return [
            {
                "id": int(r["id"]),
                "game_id": gid,
                "platform_id": int(r["platform_id"] or 0),
                "platform_name": str(r.get("platform_name") or "").strip()
                or (f"#{r['platform_id']}" if r.get("platform_id") else "—"),
                "date": int(r["date"]),
                "human": str(r.get("human") or "").strip(),
            }
            for r in payload
        ]

    def random_igdb_game_name(self) -> str:
        """Pick a random main-game title from local IGDB dumps."""
        try:
            rows = self.igdb_random_games(1)
            name = str((rows[0] or {}).get("name") or "").strip() if rows else ""
            if name:
                return name
        except Exception as exc:
            logger.warning("IGDB random game unavailable (%s)", exc)
        return random.choice(_FALLBACK_GAMES)

    def igdb_random_games(self, n: int = 5) -> list[dict[str, Any]]:
        """n random main games with Twitch mapping from local dumps."""
        db = self._igdb_db
        if db is None:
            return [{"name": random.choice(_FALLBACK_GAMES)} for _ in range(max(1, n))]
        try:
            rows = db.igdb_random_twitch_games(n)
        except Exception as exc:
            logger.warning("IGDB local random games failed (%s)", exc)
            rows = []
        out = list(rows or [])
        seen = {str(r.get("name") or "").strip().lower() for r in out}
        while len(out) < max(1, n):
            name = random.choice(_FALLBACK_GAMES)
            key = name.lower()
            if key in seen:
                break
            seen.add(key)
            out.append({"name": name})
        return out[: max(1, n)]

    def igdb_recently_released_games(self, n: int = 5) -> list[dict[str, Any]]:
        """Recent IGDB releases from local dumps (Twitch-mapped)."""
        db = self._igdb_db
        if db is None:
            return self.igdb_random_games(n)
        try:
            rows = db.igdb_recent_twitch_games(n, window=max(n * 10, 50))
            if rows:
                return rows
        except Exception as exc:
            logger.warning("IGDB local recently released failed (%s)", exc)
        return self.igdb_random_games(n)

    def igdb_top100_games(self, n: int = 5) -> list[dict[str, Any]]:
        """Sample from IGDB top-rated (local dumps, Twitch-mapped)."""
        db = self._igdb_db
        if db is None:
            return self.igdb_random_games(n)
        try:
            rows = db.igdb_top_twitch_games(n)
            if rows:
                return rows
        except Exception as exc:
            logger.warning("IGDB local top-100 failed (%s)", exc)
        return self.igdb_random_games(n)

    def _igdb_twitch_uid(self, game: dict[str, Any]) -> str:
        """Twitch category id from IGDB game row (local dump shape or nested)."""
        direct = str(game.get("twitch_uid") or "").strip()
        if direct:
            return direct
        eg_list = game.get("external_games") or []
        for eg in eg_list:
            if not isinstance(eg, dict):
                continue
            uid = str(eg.get("uid") or "").strip()
            if not uid:
                continue
            src = eg.get("external_game_source")
            if src is None:
                src = eg.get("category")
            try:
                if int(src or 0) == _IGDB_EXTERNAL_TWITCH:
                    return uid
            except (TypeError, ValueError):
                pass
            if "twitch.tv" in str(eg.get("url") or ""):
                return uid
        # Local dump map by IGDB game id when present.
        db = self._igdb_db
        if db is not None:
            try:
                gid = int(game.get("id"))
            except (TypeError, ValueError):
                gid = 0
            if gid > 0:
                try:
                    # Reverse lookup is rare; use random join path via cover helper tables.
                    # Prefer stored twitch_uid on row — already handled above.
                    pass
                except Exception:
                    pass
        return ""

    def resolve_twitch_category_for_igdb_game(
        self, game_id: int, *, game_name: str = ""
    ) -> dict[str, str] | None:
        """One IGDB game → Twitch category ``{id, name}``.

        Uses ``igdb_external_twitch`` (editions via ``version_parent``), then Helix
        search on the full title and — if empty — the part before `` - ``
        (Day One / GOTY / steelbook names that are not Twitch categories).
        """
        from search_normalize import normalize_search_query, rank_twitch_category_hits

        name = (game_name or "").strip()
        gid = int(game_id or 0)
        db = self._igdb_db
        if db is not None and gid > 0:
            try:
                uids = db.igdb_twitch_uids_for_game(gid)
            except Exception:
                logger.exception("IGDB→Twitch uid lookup failed game=%s", gid)
                uids = []
            if uids:
                uid = uids[0]
                return {"id": uid, "name": name or uid}

        queries: list[str] = []
        if name:
            queries.append(name)
        if " - " in name:
            base = name.split(" - ", 1)[0].strip()
            if base and all(base.casefold() != q.casefold() for q in queries):
                queries.append(base)

        seen_q: set[str] = set()
        for q in queries:
            key = normalize_search_query(q) or q.casefold()
            if not key or key in seen_q:
                continue
            seen_q.add(key)
            try:
                found = self.search_categories(q, first=10)
            except Exception:
                logger.exception("Twitch category search failed for %s", q)
                continue
            if not found:
                continue
            ranked = rank_twitch_category_hits(found, q, limit=5)
            nq = normalize_search_query(q)
            want = q.casefold()
            exact = next(
                (
                    c
                    for c in ranked
                    if normalize_search_query(str(c.get("name") or "")) == nq
                    or str(c.get("name") or "").casefold() == want
                ),
                None,
            )
            pick = exact or (ranked[0] if ranked else None)
            if not pick:
                continue
            cid = str(pick.get("id") or "").strip()
            cname = str(pick.get("name") or q).strip() or q
            if cid:
                return {"id": cid, "name": cname}
        return None

    def resolve_igdb_games_to_twitch_categories(
        self, games: list[dict[str, Any]]
    ) -> list[dict[str, str]]:
        """Map IGDB game rows to Twitch categories {id, name}."""
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for game in games:
            name = str(game.get("name") or "").strip()
            twitch_id = self._igdb_twitch_uid(game)
            cat_name = name
            if not twitch_id:
                try:
                    gid = int(game.get("id") or 0)
                except (TypeError, ValueError):
                    gid = 0
                cat = self.resolve_twitch_category_for_igdb_game(
                    gid, game_name=name
                )
                if not cat:
                    continue
                twitch_id = cat["id"]
                cat_name = str(cat.get("name") or name).strip() or name
            if not twitch_id or twitch_id in seen:
                continue
            seen.add(twitch_id)
            out.append({"id": twitch_id, "name": cat_name or twitch_id})
        return out

    def igdb_search_ignore_entities(
        self, query: str, *, limit_per: int = 5
    ) -> list[dict[str, Any]]:
        """Search local companies/genres/game_modes; companies as developer + publisher."""
        db = self._igdb_db
        if db is None:
            return []
        try:
            companies = db.igdb_search_by_name(
                "igdb_companies", query, limit=limit_per
            )
            genres = db.igdb_search_by_name("igdb_genres", query, limit=limit_per)
            modes = db.igdb_search_by_name(
                "igdb_game_modes", query, limit=limit_per
            )
        except Exception as exc:
            logger.warning("IGDB local ignore search failed (%s)", exc)
            return []
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()

        def _add(kind: str, row: dict[str, Any]) -> None:
            try:
                igdb_id = int(row["id"])
            except (KeyError, TypeError, ValueError):
                return
            name = str(row.get("name") or "").strip()
            if not name or igdb_id <= 0:
                return
            key = (kind, igdb_id)
            if key in seen:
                return
            seen.add(key)
            out.append({"kind": kind, "id": igdb_id, "name": name})

        for row in companies:
            _add("developer", row)
            _add("publisher", row)
        for row in genres:
            _add("genre", row)
        for row in modes:
            _add("game_mode", row)
        return out

    def igdb_game_meta_for_twitch_category(
        self, twitch_game_id: str | int | None
    ) -> dict[str, Any] | None:
        """Twitch category id → IGDB genres/modes/companies from local dumps."""
        gid = str(twitch_game_id or "").strip()
        if not gid:
            return None
        now = time.monotonic()
        cached = _igdb_twitch_meta_cache.get(gid)
        if cached is not None:
            ts, meta = cached
            if now - ts < _IGDB_TWITCH_META_TTL_SEC:
                return meta
        meta = None
        db = self._igdb_db
        if db is not None:
            try:
                meta = db.igdb_game_meta_for_twitch(gid)
            except Exception as exc:
                logger.warning("IGDB local Twitch→meta failed for %s (%s)", gid, exc)
                meta = None
        _igdb_twitch_meta_cache[gid] = (now, meta)
        return meta

    def resolve_game_description(
        self, twitch_game_id: str | int | None, *, lang: str = "en"
    ) -> str:
        """Helix category id → IGDB summary, localized to bot UI language."""
        gid = str(twitch_game_id or "").strip()
        if not gid:
            return "—"
        if gid == JUST_CHATTING_GAME_ID:
            from i18n import t

            return t("just_chatting_description", lang)
        if self._igdb_db is None:
            return "—"
        try:
            summary = self._igdb_db.igdb_summary_for_twitch(gid)
        except Exception as exc:
            logger.warning("IGDB summary lookup failed for %s (%s)", gid, exc)
            return "—"
        if not summary:
            return "—"
        return localize_igdb_summary(summary, lang, db=self._igdb_db)

    def resolve_game_store_links(
        self, twitch_game_id: str | int | None
    ) -> dict[str, str | None]:
        """Helix category id → IGDB slug + Steam app id from local dumps."""
        empty: dict[str, str | None] = {"slug": None, "steam_app_id": None}
        gid = str(twitch_game_id or "").strip()
        if not gid or self._igdb_db is None:
            return empty
        try:
            links = self._igdb_db.igdb_store_links_for_twitch(gid)
        except Exception as exc:
            logger.warning("IGDB store-link lookup failed for %s (%s)", gid, exc)
            return empty
        if not isinstance(links, dict):
            return empty
        return {
            "slug": (str(links.get("slug") or "").strip() or None),
            "steam_app_id": (str(links.get("steam_app_id") or "").strip() or None),
        }



def localize_igdb_summary(
    summary: str, lang: str, db: Any | None = None
) -> str:
    """IGDB summaries are US English; translate once into DB for non-en locales."""
    import html as _html

    text = (summary or "").strip()
    if not text:
        return "—"
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES

    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    if locale == "en":
        return _html.unescape(text)
    from translate import translation_configured

    if not translation_configured():
        return _html.unescape(text)
    cache_key = (text, locale)
    cached = _IGDB_SUMMARY_TR_CACHE.get(cache_key)
    if cached is not None:
        return cached
    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if db is not None:
        try:
            stored = db.get_igdb_summary_translation(source_hash, locale)
            if stored:
                _igdb_summary_tr_cache_put(cache_key, stored)
                return stored
        except Exception:
            logger.exception(
                "IGDB summary translation DB read failed lang=%s", locale
            )
    try:
        from translate import translate_text

        # Plain prose — never DeepL HTML mode (avoids Baldur&#x27;s in alerts).
        out = (
            translate_text(
                text,
                target_lang=locale,
                source_lang="en",
                preserve_html=False,
            ).strip()
            or text
        )
        out = _html.unescape(out)
    except Exception:
        logger.exception("IGDB summary translate failed lang=%s", locale)
        return _html.unescape(text)
    if db is not None:
        try:
            db.set_igdb_summary_translation(source_hash, locale, out)
        except Exception:
            logger.exception(
                "IGDB summary translation DB write failed lang=%s", locale
            )
    _igdb_summary_tr_cache_put(cache_key, out)
    return out


def prewarm_igdb_summary_translations(
    db: Any,
    texts: Any,
    *,
    langs: list[str] | None = None,
) -> int:
    """Translate unique EN summaries into DB for non-en locales. Returns # newly stored."""
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES
    from translate import translation_configured

    if db is None or not translation_configured():
        return 0
    want = [
        loc
        for loc in (langs or list(SUPPORTED_LOCALES))
        if loc in SUPPORTED_LOCALES and loc != DEFAULT_LOCALE
    ]
    if not want:
        return 0
    unique: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        text = (raw or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        unique.append(text)
    filled = 0
    for text in unique:
        source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        for loc in want:
            try:
                if db.get_igdb_summary_translation(source_hash, loc):
                    continue
            except Exception:
                logger.exception(
                    "IGDB summary prewarm DB read failed lang=%s", loc
                )
            localize_igdb_summary(text, loc, db=db)
            try:
                if db.get_igdb_summary_translation(source_hash, loc):
                    filled += 1
            except Exception:
                logger.exception(
                    "IGDB summary prewarm DB verify failed lang=%s", loc
                )
    return filled


def _igdb_summary_tr_cache_put(cache_key: tuple[str, str], value: str) -> None:
    if len(_IGDB_SUMMARY_TR_CACHE) >= _IGDB_SUMMARY_TR_CACHE_MAX:
        _IGDB_SUMMARY_TR_CACHE.clear()
    _IGDB_SUMMARY_TR_CACHE[cache_key] = value


def preview_stream_title(locale: str, game: str) -> str:
    """Build a sample stream title from an IGDB/Twitch game name (not 'Test stream')."""
    g = (game or "").strip() or "Just Chatting"
    if str(locale).lower().startswith("ru"):
        return random.choice(
            (
                f"Играю в {g}",
                f"{g} — прохождение",
                f"Стрим по {g}",
                f"{g}: первый взгляд",
                f"Залетаем в {g}",
            )
        )
    return random.choice(
        (
            f"Playing {g}",
            f"{g} playthrough",
            f"Streaming {g}",
            f"First look at {g}",
            f"Chilling with {g}",
        )
    )


_STREAM_NAME_MENTION_RE = re.compile(r"@([A-Za-z0-9_]{1,25})")
_STREAM_NAME_COMMAND_RE = re.compile(r"!\w+", re.UNICODE)


def strip_name_mentions_and_commands(
    title: str,
    twitch: "TwitchClient | None" = None,
) -> str:
    """Remove Twitch !commands and @logins that resolve to real Helix users."""
    if not title:
        return title
    out = _STREAM_NAME_COMMAND_RE.sub("", title)
    mentions = _STREAM_NAME_MENTION_RE.findall(out)
    if not mentions or twitch is None:
        return _tidy_stream_title(out)
    exists: dict[str, bool] = {}
    for login in {m.lower() for m in mentions}:
        try:
            exists[login] = bool(twitch.get_user(login))
        except Exception:
            exists[login] = False

    def _keep_or_drop(match: re.Match[str]) -> str:
        return "" if exists.get(match.group(1).lower()) else match.group(0)

    out = _STREAM_NAME_MENTION_RE.sub(_keep_or_drop, out)
    return _tidy_stream_title(out)


def _tidy_stream_title(text: str) -> str:
    text = re.sub(r"[^\S\n]{2,}", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


# Allowed Telegram HTML tags users may put in alert templates (not full rich blocks).
_TEMPLATE_HTML_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|tg-spoiler|blockquote)\b"
    r"|<a\s+href\s*="
    r"|<tg-emoji\b"
    r"|<span\s+class\s*=\s*[\"']?tg-spoiler",
    re.IGNORECASE,
)


TELEGRAM_CAPTION_LIMIT = 1024
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def telegram_utf16_length(text: str) -> int:
    """Telegram counts caption/text limits in UTF-16 code units."""
    return len((text or "").encode("utf-16-le")) // 2


def telegram_visible_text(text: str, *, html_mode: bool) -> str:
    """Text Telegram measures after entity parsing."""
    raw = text or ""
    if not html_mode:
        return raw
    import html as _html

    return _html.unescape(_HTML_TAG_RE.sub("", raw))


def telegram_caption_length(text: str, *, html_mode: bool) -> int:
    """Caption length as Bot API counts it: after entities parsing."""
    return telegram_utf16_length(telegram_visible_text(text, html_mode=html_mode))


def telegram_truncate_utf16(text: str, limit: int) -> str:
    """Cut text so Telegram's UTF-16 length stays within ``limit``."""
    raw = text or ""
    if telegram_utf16_length(raw) <= limit:
        return raw
    out: list[str] = []
    used = 0
    for ch in raw:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit:
            break
        out.append(ch)
        used += width
    return "".join(out)


def template_uses_html(template: str) -> bool:
    """True when the template includes Telegram HTML formatting tags."""
    text = normalize_template_html(template or "")
    if _TEMPLATE_HTML_RE.search(text):
        return True
    # These placeholders expand to <a href="…">…</a>.
    return (
        "{game_igdb}" in text
        or "{game_steam}" in text
        or "{gaugedb}" in text
    )


_IGDB_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def igdb_game_page_url(slug: str | None) -> str | None:
    s = (slug or "").strip().lower()
    if not s or not _IGDB_SLUG_RE.fullmatch(s):
        return None
    return f"https://www.igdb.com/games/{s}"


def steam_store_app_url(app_id: str | None) -> str | None:
    aid = (app_id or "").strip()
    if not aid.isdigit():
        return None
    return f"https://store.steampowered.com/app/{aid}"


def _game_name_anchor(label: str, url: str | None, *, label_escaped: bool) -> str:
    """Game name as Telegram HTML link, or plain label when url is missing."""
    import html as _html

    text = label if label_escaped else _html.escape(label or "—")
    if not url:
        return text
    return f'<a href="{_html.escape(url, quote=True)}">{text}</a>'


def twitch_profile_url(login: str) -> str:
    """Channel page URL; strips a leading @. Empty login → empty string."""
    bare = (login or "").strip().lstrip("@")
    return f"https://www.twitch.tv/{bare}" if bare else ""


def twitch_login_link_html(
    login: str,
    *,
    label: str | None = None,
    label_escaped: bool = False,
) -> str:
    """Login without @ as a Telegram HTML link to the Twitch profile."""
    bare = (login or "").strip().lstrip("@")
    if not bare:
        return ""
    return _game_name_anchor(
        label if label is not None else bare,
        twitch_profile_url(bare),
        label_escaped=label_escaped,
    )


def render_template(
    template: str,
    username: str,
    game: str = "",
    name: str = "",
    stream: dict[str, Any] | None = None,
    extra: dict[str, str] | None = None,
    *,
    strip_name_mentions: bool = False,
    twitch: "TwitchClient | None" = None,
    escape_html: bool = False,
    lang: str | None = None,
) -> str:
    """Fill template placeholders from channel + optional Helix stream payload.

    When escape_html=True, placeholder values are HTML-escaped so user HTML tags
    in the template skeleton stay intact under ParseMode.HTML.
    """
    template = normalize_template_html(template or "")
    if strip_name_mentions and "{name}" in template:
        name = strip_name_mentions_and_commands(name, twitch)
    values = _template_values(username, game, name, stream)
    provided_extra = set(extra or ())
    if extra:
        values.update(extra)
    text = template
    need_description = (
        "{game_description}" in text and "game_description" not in provided_extra
    )
    need_igdb = "{game_igdb}" in text and "game_igdb" not in provided_extra
    need_steam = "{game_steam}" in text and "game_steam" not in provided_extra
    gaugedb_keys = (
        "steam_price",
        "steam_discount",
        "steam_players",
        "steam_peak",
        "gaugedb",
        "gaugedb_url",
    )
    need_gaugedb = any(
        f"{{{k}}}" in text and k not in provided_extra for k in gaugedb_keys
    )
    twitch_game_id = (stream or {}).get("game_id")
    if need_description and twitch is not None:
        values["game_description"] = twitch.resolve_game_description(
            twitch_game_id,
            lang=lang or "en",
        )
    igdb_url: str | None = None
    steam_url: str | None = None
    steam_app_id: str | None = None
    if (need_igdb or need_steam or need_gaugedb) and twitch is not None:
        links = twitch.resolve_game_store_links(twitch_game_id)
        steam_app_id = (str(links.get("steam_app_id") or "").strip() or None)
        if need_igdb:
            igdb_url = igdb_game_page_url(links.get("slug"))
        if need_steam:
            steam_url = steam_store_app_url(steam_app_id)
    # Plain fallbacks before HTML wrap (same visible text as {game}).
    if need_igdb:
        values["game_igdb"] = values.get("game") or "—"
    if need_steam:
        values["game_steam"] = values.get("game") or "—"
    gaugedb_href: str | None = None
    if need_gaugedb:
        import gaugedb as gaugedb_mod

        summary = None
        if gaugedb_mod.api_configured() and steam_app_id:
            summary = gaugedb_mod.get_app_summary(
                steam_app_id,
                country=gaugedb_mod.default_country(lang=lang),
            )
        gdb_vals = gaugedb_mod.placeholder_values_from_summary(
            summary,
            lang=lang or "en",
            game_fallback=values.get("game") or "—",
        )
        values.update(gdb_vals)
        href = str(gdb_vals.get("gaugedb_url") or "").strip()
        gaugedb_href = href if href.startswith("http") else None
    if escape_html:
        import html as _html

        values = {k: _html.escape(v) for k, v in values.items()}
    if need_igdb:
        values["game_igdb"] = _game_name_anchor(
            values.get("game_igdb") or "—",
            igdb_url,
            label_escaped=escape_html,
        )
    if need_steam:
        values["game_steam"] = _game_name_anchor(
            values.get("game_steam") or "—",
            steam_url,
            label_escaped=escape_html,
        )
    if need_gaugedb and "{gaugedb}" in text:
        values["gaugedb"] = _game_name_anchor(
            values.get("gaugedb") or "—",
            gaugedb_href,
            label_escaped=escape_html,
        )
    # Template HTML is already normalized (code wrappers + unsupported tags).
    out = template
    # Longer keys first so {game_id} is not partially eaten by {game}.
    for key in sorted(values, key=len, reverse=True):
        out = out.replace(f"{{{key}}}", values[key])
    return out


def _template_values(
    username: str,
    game: str,
    name: str,
    stream: dict[str, Any] | None,
) -> dict[str, str]:
    values: dict[str, str] = {
        "username": username or "",
        "display_name": "—",
        "followers": "—",
        "url": "",
        "game": game or "—",
        "name": name or "—",
        "started_at": "—",
        "viewer_count": "—",
        "viewer_avg": "—",
        "viewer_peak": "—",
        "tags": "—",
        "language": "—",
        "is_mature": "—",
        "game_id": "—",
        "id": "—",
        "type": "—",
        "minutes": "—",
        "duration": "—",
        "game_description": "—",
        "game_igdb": "—",
        "game_steam": "—",
        "steam_price": "—",
        "steam_discount": "—",
        "steam_players": "—",
        "steam_peak": "—",
        "gaugedb": "—",
        "gaugedb_url": "—",
        "schedule_description": "—",
        "goodgame_status": "—",
        "vkplay_status": "—",
        "youtube_status": "—",
        "tiktok_status": "—",
        "goodgame_url": "—",
        "vkplay_url": "—",
        "youtube_url": "—",
        "tiktok_url": "—",
        "team_name": "—",
        "team_member": "—",
        "guest_login": "—",
        "guest_name": "—",
        "guest_url": "—",
        "rgg_event": "—",
        "rgg_game": "—",
        "rgg_turn": "—",
        "rgg_cell": "—",
        "rgg_distance": "—",
        "rgg_points": "—",
        "rgg_rank": "—",
        "rgg_url": "—",
    }
    if stream:
        started = stream.get("started_at")
        if started:
            values["started_at"] = str(started)
        if stream.get("viewer_count") is not None:
            values["viewer_count"] = str(stream.get("viewer_count"))
        if stream.get("viewer_avg") is not None:
            values["viewer_avg"] = str(stream.get("viewer_avg"))
        if stream.get("viewer_peak") is not None:
            values["viewer_peak"] = str(stream.get("viewer_peak"))
        tags = stream.get("tags") or []
        if isinstance(tags, list) and tags:
            values["tags"] = ", ".join(str(t) for t in tags if t)
        lang = stream.get("language")
        if lang:
            values["language"] = str(lang)
        if "is_mature" in stream:
            values["is_mature"] = "18+" if stream.get("is_mature") else "—"
        if stream.get("game_id"):
            values["game_id"] = str(stream.get("game_id"))
        if stream.get("id"):
            values["id"] = str(stream.get("id"))
        if stream.get("type"):
            values["type"] = str(stream.get("type"))
        if stream.get("game_name") and not game:
            values["game"] = str(stream.get("game_name"))
        if stream.get("title") and not name:
            values["name"] = str(stream.get("title"))
        if stream.get("user_login") and not username:
            values["username"] = str(stream.get("user_login"))
        display = str(stream.get("display_name") or "").strip()
        if display:
            values["display_name"] = display
        followers = stream.get("followers")
        if followers is not None and str(followers).strip() != "":
            values["followers"] = str(followers).strip()
    stream_url = str((stream or {}).get("url") or "").strip()
    values["url"] = stream_url or twitch_profile_url(values["username"])
    return values


_TEMPLATE_PLACEHOLDERS = (
    "username",
    "display_name",
    "followers",
    "url",
    "game",
    "name",
    "started_at",
    "viewer_count",
    "viewer_avg",
    "viewer_peak",
    "tags",
    "language",
    "is_mature",
    "game_id",
    "id",
    "type",
    "minutes",
    "duration",
    "game_description",
    "game_igdb",
    "game_steam",
    "steam_price",
    "steam_discount",
    "steam_players",
    "steam_peak",
    "gaugedb",
    "gaugedb_url",
    "schedule_description",
    "goodgame_status",
    "vkplay_status",
    "youtube_status",
    "tiktok_status",
    "goodgame_url",
    "vkplay_url",
    "youtube_url",
    "tiktok_url",
    "team_name",
    "team_member",
    "guest_login",
    "guest_name",
    "guest_url",
    "rgg_event",
    "rgg_game",
    "rgg_turn",
    "rgg_cell",
    "rgg_distance",
    "rgg_points",
    "rgg_rank",
    "rgg_url",
)
_STREAM_SNAPSHOT_KEYS = (
    "user_id",
    "user_login",
    "user_name",
    "game_id",
    "game_name",
    "title",
    "viewer_count",
    "started_at",
    "thumbnail_url",
    "tags",
    "language",
    "is_mature",
    "id",
    "type",
)
# Common wrong placeholder names → canonical token (without braces).
_PLACEHOLDER_ALIASES: dict[str, str] = {
    "title": "name",
    "streamtitle": "name",
    "stream_title": "name",
    "streamname": "name",
    "stream_name": "name",
    "streamer": "username",
    "channel": "username",
    "displayname": "display_name",
    "display": "display_name",
    "channel_name": "display_name",
    "subs": "followers",
    "subscribers": "followers",
    "follower_count": "followers",
    "subscriber_count": "followers",
    "login": "username",
    "user": "username",
    "link": "url",
    "twitch_url": "url",
    "team": "team_name",
    "twitch_team": "team_name",
    "teamname": "team_name",
    "teammember": "team_member",
    "member": "team_member",
    "team_user": "team_member",
    "guest": "guest_login",
    "guestlogin": "guest_login",
    "guestname": "guest_name",
    "guest_display": "guest_name",
    "guestlink": "guest_url",
    "guest_link": "guest_url",
    "stream_url": "url",
    "channel_url": "url",
    "profile_url": "url",
    "streamer_url": "url",
    "viewers": "viewer_count",
    "viewercount": "viewer_count",
    "viewer": "viewer_count",
    "avgviewers": "viewer_avg",
    "avg_viewers": "viewer_avg",
    "average_viewers": "viewer_avg",
    "viewers_avg": "viewer_avg",
    "vieweravg": "viewer_avg",
    "peakviewers": "viewer_peak",
    "peak_viewers": "viewer_peak",
    "viewers_peak": "viewer_peak",
    "viewerpeak": "viewer_peak",
    "gamename": "game",
    "game_name": "game",
    "category": "game",
    "started": "started_at",
    "start": "started_at",
    "starttime": "started_at",
    "start_time": "started_at",
    "mature": "is_mature",
    "lang": "language",
    "length": "duration",
    "streamid": "id",
    "stream_id": "id",
    "gamedescription": "game_description",
    "game_desc": "game_description",
    "game_descriotion": "game_description",
    "igdb_summary": "game_description",
    "gameigdb": "game_igdb",
    "igdb_game": "game_igdb",
    "game_igdb_link": "game_igdb",
    "gamesteam": "game_steam",
    "steam_game": "game_steam",
    "game_steam_link": "game_steam",
    "steamprice": "steam_price",
    "steam_cost": "steam_price",
    "steamdiscount": "steam_discount",
    "steam_sale": "steam_discount",
    "steamplayers": "steam_players",
    "steam_concurrent": "steam_players",
    "steampeak": "steam_peak",
    "steam_peak_players": "steam_peak",
    "gaugedblink": "gaugedb",
    "gauge_db": "gaugedb",
    "gaugedburl": "gaugedb_url",
    "gaugedb_link": "gaugedb_url",
    "scheduledescription": "schedule_description",
    "schedule_desc": "schedule_description",
    "schedule_title": "schedule_description",
    "gg_status": "goodgame_status",
    "vk_status": "vkplay_status",
    "yt_status": "youtube_status",
    "tt_status": "tiktok_status",
    "tiktok_live_status": "tiktok_status",
    "gg_url": "goodgame_url",
    "vk_url": "vkplay_url",
    "yt_url": "youtube_url",
    "tt_url": "tiktok_url",
    "goodgame_stream": "goodgame_url",
    "vkplay_stream": "vkplay_url",
    "youtube_stream": "youtube_url",
    "tiktok_stream": "tiktok_url",
}
# Telegram may linkify these even without a scheme; used to decide link-preview UI.
_TEMPLATE_LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|twitch\.tv/)", re.IGNORECASE
)


_MULTISTREAM_URL_TOKENS = (
    "{goodgame_url}",
    "{vkplay_url}",
    "{youtube_url}",
    "{tiktok_url}",
)


def template_has_link(template: str) -> bool:
    """True if the template text is likely to produce a Telegram link preview."""
    text = template or ""
    if "{url}" in text:
        return True
    if any(tok in text for tok in _MULTISTREAM_URL_TOKENS):
        return True
    return bool(_TEMPLATE_LINK_RE.search(text))


# Link placeholders and literal URLs. Telegram does not linkify monospace text,
# so these must never stay inside <code>/<pre>.
_TEMPLATE_LINK_TOKEN_RE = re.compile(
    r"\{(?:url|game_igdb|game_steam|goodgame_url|vkplay_url|youtube_url"
    r"|tiktok_url)\}"
    r"|(?:https?://|www\.|t\.me/|telegram\.me/|twitch\.tv/)[^\s<>]*",
    re.IGNORECASE,
)
_CODE_BLOCK_RE = re.compile(r"<(code|pre)>(.*?)</\1>", re.IGNORECASE | re.DOTALL)


def _peel_outer_code_template(text: str) -> str:
    """Unwrap a single outer <code>/<pre> around the whole template.

    Users often copy the wizard example, which Telegram shows in monospace; the
    paste arrives as HTML ``<code>…</code>``. An optional trailing ``{url}`` from
    the link-check step is kept. Uses the *first* closing tag so multi-span
    templates like ``<code>a</code> text <code>b</code>`` are left alone.
    Nested ``<pre><code>…</code></pre>`` is peeled one layer per pass.
    """
    out = text
    while True:
        s = out.strip()
        low = s.lower()
        if low.startswith("<code>"):
            open_tag, close_tag = "<code>", "</code>"
        elif low.startswith("<pre>"):
            open_tag, close_tag = "<pre>", "</pre>"
        else:
            return out
        close_idx = low.find(close_tag, len(open_tag))
        if close_idx < 0:
            return out
        body = s[len(open_tag) : close_idx]
        rest = s[close_idx + len(close_tag) :].strip()
        if rest not in ("", "{url}"):
            return out
        out = f"{body}\n{{url}}" if rest == "{url}" else body


def _code_body_has_placeholder_or_link(body: str) -> bool:
    """True when a <code>/<pre> body should be unwrapped for delivery."""
    if _TEMPLATE_LINK_TOKEN_RE.search(body):
        return True
    if "{" not in body:
        return False
    for name in _TEMPLATE_PLACEHOLDERS:
        if f"{{{name}}}" in body:
            return True
    return False


def strip_code_around_links(text: str) -> str:
    """Sanitize template HTML code wrappers for Telegram delivery.

    1. Unwrap a single outer ``<code>``/``<pre>`` around the whole template
       (users copy the wizard example which is shown in monospace). An optional
       trailing ``{url}`` from the link-check step stays.
    2. Unwrap any remaining ``<code>``/``<pre>`` that contains a known
       placeholder or a link — users often paste monospace from the
       placeholders page; Telegram also does not make monospace links clickable.

    Inline monospace without placeholders/links (e.g. ``… <code>live</code> …``)
    is kept.
    """
    if not text or "<" not in text:
        return text
    out = _peel_outer_code_template(text)
    while True:
        def _unwrap(match: re.Match[str]) -> str:
            body = match.group(2)
            return body if _code_body_has_placeholder_or_link(body) else match.group(0)

        # A loop handles <pre><code>{url}</code></pre>: the inner block goes
        # first, then the outer pre sees a bare link.
        new = _CODE_BLOCK_RE.sub(_unwrap, out)
        if new == out:
            return out
        out = new


# Real or escaped tags users paste into a template. Bare "<" in "A < B" is not a tag.
_TEMPLATE_HTMLISH_RE = re.compile(
    r"</?[a-zA-Z]|</?tg-|&lt;/?[a-zA-Z]|&lt;/?tg-",
    re.IGNORECASE,
)
_ESCAPED_TEMPLATE_TAG_RE = re.compile(
    r"&lt;/?[a-zA-Z]|&lt;/?tg-",
    re.IGNORECASE,
)
_TEMPLATE_TAG_CANON = {
    "b": "b",
    "strong": "b",
    "i": "i",
    "em": "i",
    "u": "u",
    "ins": "u",
    "s": "s",
    "strike": "s",
    "del": "s",
    "code": "code",
    "pre": "pre",
    "a": "a",
    "tg-spoiler": "tg-spoiler",
    "tg-emoji": "tg-emoji",
    "blockquote": "blockquote",
    "span": "tg-spoiler",
}
_TEMPLATE_HREF_RE = re.compile(r"^(?:https?://|tg://)", re.IGNORECASE)


def _recover_escaped_template_html(text: str) -> str:
    """Turn pasted tag source into real tags when the copy escaped them.

    A monospace selection can split ``<a href=…>`` into ``<pre>&lt;a</pre>`` plus
    the rest of the source. Unwrap those wrappers only when escaped tags are
    present, so an intentional ``<code>{name}</code>`` stays until the later
    placeholder pass.
    """
    import html as _html

    if not _ESCAPED_TEMPLATE_TAG_RE.search(text):
        return text
    if "<pre>" in text.lower() or "<code>" in text.lower():
        text = re.sub(r"</?(?:pre|code)>", "", text, flags=re.IGNORECASE)
    return _html.unescape(text)


def _template_start_tag(tag: str, attrs: list[tuple[str, str | None]]) -> str | None:
    """Telegram HTML opener to keep, or None to drop the tag and keep its text."""
    import html as _html

    canon = _TEMPLATE_TAG_CANON.get(tag)
    if canon is None:
        return None
    attr = {str(k).lower(): (v or "") for k, v in attrs}
    if tag == "span":
        classes = attr.get("class", "").lower().split()
        if "tg-spoiler" not in classes:
            return None
        return "<tg-spoiler>"
    if canon == "a":
        href = attr.get("href", "").strip()
        if not _TEMPLATE_HREF_RE.match(href):
            return None
        return f'<a href="{_html.escape(href, quote=True)}">'
    if canon == "tg-emoji":
        emoji_id = attr.get("emoji-id", "").strip()
        if not emoji_id.isdigit():
            return None
        return f'<tg-emoji emoji-id="{emoji_id}">'
    if canon == "blockquote" and "expandable" in attr:
        return "<blockquote expandable>"
    if canon == "pre":
        lang = attr.get("language", "").strip() or attr.get("class", "").strip()
        if lang.lower().startswith("language-"):
            lang = lang[9:]
        if lang and re.fullmatch(r"[A-Za-z0-9_+-]+", lang):
            return f'<pre language="{lang}">'
        return "<pre>"
    return f"<{canon}>"


class _TelegramTemplateHtmlParser:
    """Rewrite template HTML to the Telegram subset. Stdlib parser, no new deps."""

    def __init__(self) -> None:
        from html.parser import HTMLParser

        class _Parser(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []
                self.stack: list[str] = []

            def handle_starttag(
                self, tag: str, attrs: list[tuple[str, str | None]]
            ) -> None:
                name = tag.lower()
                if name == "br":
                    self.parts.append("\n")
                    return
                if name in ("p", "div"):
                    if self.parts and not str(self.parts[-1]).endswith("\n"):
                        self.parts.append("\n")
                    return
                opened = _template_start_tag(name, attrs)
                if opened is None:
                    return
                self.parts.append(opened)
                canon = _TEMPLATE_TAG_CANON.get(name)
                if canon:
                    self.stack.append(canon)

            def handle_endtag(self, tag: str) -> None:
                canon = _TEMPLATE_TAG_CANON.get(tag.lower())
                if not canon or canon not in self.stack:
                    return
                while self.stack:
                    top = self.stack.pop()
                    self.parts.append(f"</{top}>")
                    if top == canon:
                        break

            def handle_startendtag(
                self, tag: str, attrs: list[tuple[str, str | None]]
            ) -> None:
                if tag.lower() == "br":
                    self.parts.append("\n")

            def handle_data(self, data: str) -> None:
                import html as _html

                self.parts.append(_html.escape(data, quote=False))

            def close(self) -> None:
                super().close()
                while self.stack:
                    self.parts.append(f"</{self.stack.pop()}>")

        self._parser = _Parser()

    def rewrite(self, text: str) -> str:
        self._parser.feed(text)
        self._parser.close()
        return "".join(self._parser.parts)


# Basic markdown markers users may paste into a template. Cheap gate so plain
# templates skip the conversion regexes entirely.
_MD_MARKER_RE = re.compile(r"[*_`~\[]")
_MD_STASH_RE = re.compile("\ue000(\\d+)\ue001")


def _md_inline_format(text: str) -> str:
    """Telegram-style inline markdown → HTML tags (bold/italic/strike)."""
    # **bold** first so the single-* pass does not eat the inner stars.
    text = re.sub(r"\*\*(\S(?:[^*]*\S)?)\*\*", r"<b>\1</b>", text)
    text = re.sub(
        r"(?<![\w*])\*(\S(?:[^*\n]*?\S)?)\*(?![\w*\ufe0f\u20e3])",
        r"<b>\1</b>",
        text,
    )
    text = re.sub(r"(?<![\w])_([^_\n]+)_(?![\w])", r"<i>\1</i>", text)
    text = re.sub(r"~~([^~\n]+)~~", r"<s>\1</s>", text)
    return text


def _markdown_template_to_html(text: str) -> str:
    """Convert basic markdown in an alert template to Telegram HTML.

    Supports ``*bold*`` / ``**bold**``, ``_italic_``, `` `code` ``,
    ```` ```pre``` ````, ``[text](url)`` and ``~~strike~~``. Code spans and
    link targets are stashed first so their contents stay literal; the result
    feeds the regular HTML normalizer which validates tags and escapes data.
    """
    if not text or not _MD_MARKER_RE.search(text):
        return text
    stash: list[tuple[str, ...]] = []

    def _keep(*parts: str) -> str:
        stash.append(parts)
        return f"\ue000{len(stash) - 1}\ue001"

    text = re.sub(r"```([^`]+)```", lambda m: _keep("pre", m.group(1)), text)
    text = re.sub(r"`([^`\n]+)`", lambda m: _keep("code", m.group(1)), text)
    text = re.sub(
        r"\[([^\]\n]+)\]\(([^)\s]+)\)",
        lambda m: _keep("link", m.group(1), m.group(2)),
        text,
    )
    # Bare URLs are linkified by Telegram; keep their chars out of inline marks.
    text = re.sub(
        r"(?:https?://|tg://)[^\s<>\"'()\[\]]+",
        lambda m: _keep("url", m.group(0)),
        text,
    )
    text = _md_inline_format(text)

    import html as _html

    def _restore(m: re.Match[str]) -> str:
        parts = stash[int(m.group(1))]
        kind = parts[0]
        if kind == "pre":
            return f"<pre>{parts[1]}</pre>"
        if kind == "code":
            return f"<code>{parts[1]}</code>"
        if kind == "url":
            return _html.escape(parts[1], quote=False)
        label, url = parts[1], parts[2]
        href = _html.escape(url, quote=True)
        return f'<a href="{href}">{_md_inline_format(label)}</a>'

    return _MD_STASH_RE.sub(_restore, text)


def normalize_template_html(text: str) -> str:
    """Keep Telegram HTML that can be applied; strip the rest.

    Basic markdown (``*bold*``, ``_italic_``, `` `code` ``, ``[t](url)``) is
    converted to HTML first. Escaped paste (``&lt;a href=…&gt;``) is restored.
    Unsupported tags drop out and their text stays. Plain templates without
    tags are unchanged, including a bare ``<`` that is not a tag.
    """
    raw = text or ""
    if not raw:
        return raw
    if _TEMPLATE_HTMLISH_RE.search(raw):
        raw = _recover_escaped_template_html(raw)
    raw = _markdown_template_to_html(raw)
    if not _TEMPLATE_HTMLISH_RE.search(raw):
        return raw
    cleaned = strip_code_around_links(raw)
    if not _TEMPLATE_HTMLISH_RE.search(cleaned):
        return cleaned
    try:
        return _TelegramTemplateHtmlParser().rewrite(cleaned)
    except Exception:
        logger.exception("template HTML normalize failed")
        return cleaned


_KNOWN_PLACEHOLDER_TOKENS = frozenset(f"{{{p}}}" for p in _TEMPLATE_PLACEHOLDERS)
# Brace-ish tokens: {game}, {game), (game}, [name}, {User_Name}, …
_PLACEHOLDER_CANDIDATE_RE = re.compile(
    r"[{(\[]\s*([A-Za-z_][A-Za-z0-9_\-]*)\s*[})\]]"
)


def _placeholder_typo_suggestion(inner: str) -> str | None:
    raw = inner.lower()
    compact = raw.replace("-", "").replace("_", "")
    if raw in _PLACEHOLDER_ALIASES:
        return f"{{{_PLACEHOLDER_ALIASES[raw]}}}"
    if compact in _PLACEHOLDER_ALIASES:
        return f"{{{_PLACEHOLDER_ALIASES[compact]}}}"
    if compact in _TEMPLATE_PLACEHOLDERS:
        return f"{{{compact}}}"
    close = get_close_matches(compact, list(_TEMPLATE_PLACEHOLDERS), n=1, cutoff=0.7)
    if close:
        return f"{{{close[0]}}}"
    return None


def find_placeholder_typos(template: str) -> list[tuple[str, str]]:
    """Return [(found_token, suggested_placeholder), ...] for likely typos."""
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for match in _PLACEHOLDER_CANDIDATE_RE.finditer(template):
        token = match.group(0)
        if "{" not in token and "}" not in token:
            continue
        if token in _KNOWN_PLACEHOLDER_TOKENS:
            continue
        if token in seen:
            continue
        suggested = _placeholder_typo_suggestion(match.group(1))
        if not suggested:
            continue
        seen.add(token)
        results.append((token, suggested))
    return results


def fix_placeholder_typos(template: str) -> str:
    """Replace likely placeholder typos with canonical {key} tokens."""
    typos = find_placeholder_typos(template)
    if not typos:
        return template
    out = template
    for found, suggested in sorted(typos, key=lambda item: len(item[0]), reverse=True):
        out = out.replace(found, suggested)
    return out


def stream_end_snapshot(stream: dict[str, Any]) -> dict[str, Any] | None:
    """Helix stream fields to reuse when the channel goes offline."""
    if not stream:
        return None
    out: dict[str, Any] = {}
    for key in _STREAM_SNAPSHOT_KEYS:
        if key not in stream:
            continue
        val = stream[key]
        if val is None:
            continue
        if key == "tags" and isinstance(val, list):
            tags = [str(tag) for tag in val if tag]
            if tags:
                out[key] = tags
            continue
        out[key] = val
    if not out:
        return None
    gid = str(out.get("game_id") or "").strip()
    gname = str(out.get("game_name") or "").strip()
    if (
        not gid
        and not gname
        and not out.get("title")
        and not out.get("user_login")
    ):
        return None
    return out


def _same_live_stream(prev: dict[str, Any] | None, snap: dict[str, Any]) -> bool:
    if not prev:
        return False
    prev_id, snap_id = prev.get("id"), snap.get("id")
    if prev_id or snap_id:
        return bool(prev_id) and bool(snap_id) and str(prev_id) == str(snap_id)
    prev_start, snap_start = prev.get("started_at"), snap.get("started_at")
    if prev_start and snap_start:
        return str(prev_start) == str(snap_start)
    return False


def accumulate_viewer_stats(
    prev: dict[str, Any] | None,
    snap: dict[str, Any],
) -> dict[str, Any]:
    """Fold Helix viewer_count into running avg/peak on the end-alert snapshot.

    Average is over bot poll samples for this stream id (not Twitch Analytics).
    """
    out = dict(snap)
    raw = out.get("viewer_count")
    if raw is None:
        return out
    try:
        viewers = int(raw)
    except (TypeError, ValueError):
        return out
    if viewers < 0:
        return out
    if _same_live_stream(prev, out):
        total = int(prev.get("_viewer_sum") or 0) + viewers  # type: ignore[union-attr]
        n = int(prev.get("_viewer_n") or 0) + 1  # type: ignore[union-attr]
        peak = max(int(prev.get("viewer_peak") or 0), viewers)  # type: ignore[union-attr]
    else:
        total, n, peak = viewers, 1, viewers
    out["_viewer_sum"] = total
    out["_viewer_n"] = n
    out["viewer_peak"] = peak
    out["viewer_avg"] = int(round(total / n)) if n else viewers
    return out


def stream_duration_minutes(stream: dict[str, Any] | None) -> str:
    """Whole minutes from started_at to ended_at (or now). «—» if unknown."""
    started = (stream or {}).get("started_at")
    if not started:
        return "—"
    try:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        ended_raw = (stream or {}).get("ended_at")
        if ended_raw:
            end = datetime.fromisoformat(str(ended_raw).replace("Z", "+00:00"))
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
        else:
            end = datetime.now(timezone.utc)
        delta = end - start
        return str(max(1, int(delta.total_seconds() // 60)))
    except (TypeError, ValueError):
        return "—"


# ponytail: Twitch category → IGDB meta TTL; ceiling = process memory / stale genres.
_igdb_twitch_meta_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_IGDB_TWITCH_META_TTL_SEC = 6 * 3600
# ponytail: process-local L1 for DeepL IGDB summaries; DB is durable L2.
_IGDB_SUMMARY_TR_CACHE: dict[tuple[str, str], str] = {}
_IGDB_SUMMARY_TR_CACHE_MAX = 512
IGNORE_IGDB_KINDS = frozenset({"developer", "publisher", "genre", "game_mode"})
IGNORE_IGDB_MAX = 20
IGNORE_IGDB_BETA_ID = "ignore-igdb-categories"


def parse_ignore_igdb_entries(raw: Any) -> list[dict[str, Any]]:
    """Normalize stored JSON list of {kind, id, name}."""
    if raw is None or raw == "":
        return []
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        if kind not in IGNORE_IGDB_KINDS:
            continue
        try:
            igdb_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if igdb_id <= 0:
            continue
        key = (kind, igdb_id)
        if key in seen:
            continue
        seen.add(key)
        name = str(item.get("name") or "").strip() or str(igdb_id)
        out.append({"kind": kind, "id": igdb_id, "name": name})
        if len(out) >= IGNORE_IGDB_MAX:
            break
    return out


def dump_ignore_igdb_entries(entries: list[dict[str, Any]] | None) -> str:
    return json.dumps(parse_ignore_igdb_entries(entries or []), ensure_ascii=False)


def should_ignore_igdb_categories(
    meta: dict[str, Any] | None,
    stored: list[dict[str, Any]] | None,
) -> bool:
    """True when IGDB game meta intersects stored ignore entities."""
    if not meta or not stored:
        return False
    genre_ids = {int(x) for x in (meta.get("genres") or []) if x is not None}
    mode_ids = {int(x) for x in (meta.get("game_modes") or []) if x is not None}
    dev_ids = {int(x) for x in (meta.get("developers") or []) if x is not None}
    pub_ids = {int(x) for x in (meta.get("publishers") or []) if x is not None}
    for entry in parse_ignore_igdb_entries(stored):
        kind = entry["kind"]
        igdb_id = int(entry["id"])
        if kind == "genre" and igdb_id in genre_ids:
            return True
        if kind == "game_mode" and igdb_id in mode_ids:
            return True
        if kind == "developer" and igdb_id in dev_ids:
            return True
        if kind == "publisher" and igdb_id in pub_ids:
            return True
    return False


def normalize_ignore_keywords(text: str) -> str:
    parts = [part.strip() for part in text.split(",")]
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        key = part.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(part)
    return ", ".join(out)


def merge_ignore_keywords(*parts: str) -> str:
    return normalize_ignore_keywords(", ".join(parts))


def should_ignore_stream(ignore_keywords: str, game: str, title: str) -> bool:
    if not ignore_keywords.strip():
        return False
    game_text = game or ""
    title_text = title or ""
    for raw in ignore_keywords.split(","):
        keyword = raw.strip()
        if not keyword:
            continue
        try:
            pattern = re.compile(keyword, re.IGNORECASE)
        except re.error:
            # ponytail: invalid regex → literal substring; ceiling: no user-facing validation
            needle = keyword.lower()
            if needle in game_text.lower() or needle in title_text.lower():
                return True
            continue
        if pattern.search(game_text) or pattern.search(title_text):
            return True
    return False


def filter_streams_for_watch(
    streams: list[dict[str, Any]],
    *,
    min_viewers: int = 0,
    max_viewers: int | None = None,
    exclude_mature: bool = False,
    tags: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Client-side filters Helix does not support as query params."""
    need_tags = [t.strip().lower() for t in (tags or []) if t and str(t).strip()]
    out: list[dict[str, Any]] = []
    for s in streams:
        viewers = int(s.get("viewer_count") or 0)
        if viewers < min_viewers:
            continue
        if max_viewers is not None and viewers > max_viewers:
            continue
        if exclude_mature and bool(s.get("is_mature")):
            continue
        if need_tags:
            stream_tags = {
                str(t).strip().lower()
                for t in (s.get("tags") or [])
                if t is not None and str(t).strip()
            }
            if not all(tag in stream_tags for tag in need_tags):
                continue
        out.append(s)
    return out


def normalize_watch_tags(text: str, *, limit: int = 10) -> list[str]:
    """Parse comma/semicolon-separated Twitch tags; preserve first-seen casing."""
    out: list[str] = []
    seen: set[str] = set()
    for part in text.replace(";", ",").split(","):
        tag = part.strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if len(out) >= limit:
            break
    return out


def pick_random_streams(
    streams: list[dict[str, Any]],
    n: int = 5,
    *,
    prefer_language: str | None = None,
) -> list[dict[str, Any]]:
    """Dedupe by user_id, then sample up to n streams (optional language priority)."""
    by_user: dict[str, dict[str, Any]] = {}
    for s in streams:
        uid = str(s.get("user_id") or "")
        if uid and uid not in by_user:
            by_user[uid] = s
    unique = list(by_user.values())
    prefer = (prefer_language or "").strip().lower()
    if prefer:
        preferred = [
            s
            for s in unique
            if str(s.get("language") or "").strip().lower() == prefer
        ]
        others = [
            s
            for s in unique
            if str(s.get("language") or "").strip().lower() != prefer
        ]
        random.shuffle(preferred)
        random.shuffle(others)
        ordered = preferred + others
        return ordered[:n]
    if len(unique) <= n:
        random.shuffle(unique)
        return unique
    return random.sample(unique, n)


def _parse_twitchdrops_app_campaign(raw: dict[str, Any]) -> dict[str, Any] | None:
    campaign_id = str(raw.get("id") or "").strip()
    if not campaign_id:
        return None
    game_id = str(raw.get("gameId") or "").strip()
    game_name = str(raw.get("game") or "").strip()
    game_slug = str(raw.get("gameSlug") or "").strip()
    if game_id and game_slug:
        _twitchdrops_app_slug_by_game_id[game_id] = game_slug
    drops_raw = raw.get("drops") or []
    drops: list[dict[str, Any]] = []
    how_parts: list[str] = []
    for d in drops_raw if isinstance(drops_raw, list) else []:
        if not isinstance(d, dict):
            continue
        minutes = d.get("requiredMinutes")
        try:
            required = int(minutes) if minutes is not None else None
        except (TypeError, ValueError):
            required = None
        drop_name = str(d.get("name") or d.get("rewardName") or "").strip()
        reward = str(d.get("rewardName") or "").strip()
        names = [reward] if reward and reward != drop_name else []
        drops.append(
            {
                "id": str(d.get("id") or ""),
                "name": drop_name,
                "required_minutes": required,
                "benefit_names": names,
            }
        )
        bit = drop_name or reward
        if required is not None and bit:
            how_parts.append(f"{bit}: {required} min")
        elif bit:
            how_parts.append(bit)
    details = str(raw.get("description") or "").strip()
    how_to_earn = details or "; ".join(how_parts)
    return {
        "id": campaign_id,
        "name": str(raw.get("name") or "").strip(),
        "status": str(raw.get("status") or "").strip(),
        "game_id": game_id,
        "game_name": game_name,
        "game_slug": game_slug,
        "starts_at": str(raw.get("startAt") or ""),
        "ends_at": str(raw.get("endAt") or ""),
        "how_to_earn": how_to_earn,
        "drops": drops,
    }


def fetch_twitchdrops_app_campaigns(
    *, sort: str = "new", session: requests.Session | None = None
) -> list[dict[str, Any]]:
    """Active campaigns from https://twitchdrops.app/?sort=new (public JSON)."""
    http = session if session is not None else requests
    resp = http.get(
        f"{_TWITCHDROPS_APP_BASE}/api/drops",
        params={"sort": sort or "new"},
        headers={"User-Agent": _TWITCHDROPS_APP_UA, "Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    body = resp.json()
    raw_list = body.get("campaigns") if isinstance(body, dict) else body
    out: list[dict[str, Any]] = []
    for raw in raw_list if isinstance(raw_list, list) else []:
        if not isinstance(raw, dict):
            continue
        parsed = _parse_twitchdrops_app_campaign(raw)
        if parsed:
            out.append(parsed)
    return out


def twitchdrops_app_game_url(game_slug: str) -> str:
    """Canonical public game page on twitchdrops.app (link only — no scrape)."""
    slug = re.sub(r"[^a-z0-9\-]", "", str(game_slug or "").strip().lower())
    if not slug:
        return ""
    return f"{_TWITCHDROPS_APP_BASE}/game/{slug}"



TWITCH_STATUS_URL = "https://status.twitch.com/api/v2/summary.json"


def fetch_twitch_status_summary(session: requests.Session | None = None) -> dict[str, Any]:
    """Fetch Twitch Statuspage summary JSON (status.twitch.com)."""
    http = session if session is not None else requests
    response = http.get(TWITCH_STATUS_URL, timeout=15)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Twitch status summary is not an object")
    return data


def twitch_status_fingerprint(
    summary: dict[str, Any],
) -> tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    """Comparable snapshot: indicator, components, active incidents."""
    status = summary.get("status") or {}
    indicator = str(status.get("indicator") or "none")
    components: list[tuple[str, str]] = []
    for comp in summary.get("components") or []:
        if not isinstance(comp, dict) or comp.get("group"):
            continue
        name = str(comp.get("name") or "").strip()
        if not name:
            continue
        components.append((name, str(comp.get("status") or "operational")))
    components.sort(key=lambda item: item[0].lower())
    incidents: list[tuple[str, str]] = []
    for incident in summary.get("incidents") or []:
        if not isinstance(incident, dict):
            continue
        incident_id = str(incident.get("id") or "").strip()
        if not incident_id:
            continue
        incidents.append((incident_id, str(incident.get("status") or "")))
    incidents.sort(key=lambda item: item[0])
    return indicator, tuple(components), tuple(incidents)
