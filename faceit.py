"""FACEIT Data API client (server-side API key).

Docs: https://docs.faceit.com/api/data/
Auth: Authorization: Bearer <FACEIT_API_KEY>
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

from config import FACEIT_API_KEY

logger = logging.getLogger(__name__)

DATA_API_BASE = "https://open.faceit.com/data/v4"
DEFAULT_GAME = "cs2"
SUPPORTED_GAMES: tuple[str, ...] = ("cs2", "valorant", "dota2")
FACEIT_PLAYER_URL = "https://www.faceit.com/en/players/{nickname}"
FACEIT_MATCH_URL = "https://www.faceit.com/en/cs2/room/{match_id}"
FACEIT_CHAMPIONSHIP_URL = "https://www.faceit.com/en/championship/{championship_id}"

_SESSION = requests.Session()
_SESSION.headers.update({"Accept": "application/json"})

# (player_id, game) → (expires_at, elo, level, nickname)
_stats_cache: dict[tuple[str, str], tuple[float, str, str, str]] = {}
_STATS_TTL_SEC = 3600.0


class FaceitError(Exception):
    """FACEIT API or config error."""


def api_configured() -> bool:
    return bool(FACEIT_API_KEY)


def _auth_headers() -> dict[str, str]:
    if not FACEIT_API_KEY:
        raise FaceitError("FACEIT_API_KEY is not set")
    return {"Authorization": f"Bearer {FACEIT_API_KEY}"}


def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    url = f"{DATA_API_BASE}{path}"
    headers = _auth_headers()
    for attempt in range(3):
        try:
            resp = _SESSION.request(
                method, url, headers=headers, params=params, timeout=timeout
            )
        except requests.RequestException as exc:
            logger.warning("FACEIT request failed path=%s err=%s", path, exc)
            raise FaceitError(str(exc)) from exc
        if resp.status_code == 429:
            retry = resp.headers.get("Retry-After")
            wait = float(retry) if retry and str(retry).isdigit() else 1.0 + attempt
            time.sleep(min(wait, 10.0))
            continue
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            logger.warning(
                "FACEIT HTTP %s path=%s body=%s",
                resp.status_code,
                path,
                (resp.text or "")[:200],
            )
            raise FaceitError(f"FACEIT HTTP {resp.status_code}")
        if not resp.content:
            return None
        return resp.json()
    raise FaceitError("FACEIT rate limited")


def get_player(
    *,
    nickname: str | None = None,
    player_id: str | None = None,
    game: str = DEFAULT_GAME,
) -> dict[str, Any] | None:
    """Resolve player by nickname or id. Returns None if not found."""
    nick = (nickname or "").strip()
    pid = (player_id or "").strip()
    game = (game or DEFAULT_GAME).strip().lower() or DEFAULT_GAME
    if pid:
        data = _request("GET", f"/players/{pid}")
        return data if isinstance(data, dict) else None
    if not nick:
        return None
    data = _request("GET", "/players", params={"nickname": nick, "game": game})
    return data if isinstance(data, dict) else None


def player_skill(
    player: dict[str, Any], game: str = DEFAULT_GAME
) -> tuple[str, str]:
    """Return (elo, skill_level) strings from player payload games map."""
    game = (game or DEFAULT_GAME).strip().lower() or DEFAULT_GAME
    games = player.get("games") if isinstance(player, dict) else None
    if not isinstance(games, dict):
        return "—", "—"
    info = games.get(game) if isinstance(games.get(game), dict) else None
    if not info:
        return "—", "—"
    elo = str(info.get("faceit_elo") or info.get("elo") or "—")
    level = str(info.get("skill_level") or info.get("level") or "—")
    return elo or "—", level or "—"


def get_player_stats_cached(
    player_id: str, game: str = DEFAULT_GAME
) -> tuple[str, str, str]:
    """Return (elo, level, nickname) with ~1h cache. Fail-soft → em dashes."""
    pid = (player_id or "").strip()
    game = (game or DEFAULT_GAME).strip().lower() or DEFAULT_GAME
    if not pid or not api_configured():
        return "—", "—", "—"
    key = (pid, game)
    now = time.time()
    hit = _stats_cache.get(key)
    if hit and hit[0] > now:
        return hit[1], hit[2], hit[3]
    try:
        player = get_player(player_id=pid, game=game)
        if not player:
            return "—", "—", "—"
        elo, level = player_skill(player, game)
        nick = str(player.get("nickname") or "—")
        _stats_cache[key] = (now + _STATS_TTL_SEC, elo, level, nick)
        return elo, level, nick
    except FaceitError:
        logger.exception("FACEIT stats cache miss player_id=%s", pid)
        return "—", "—", "—"


def player_matches(
    player_id: str,
    game: str = DEFAULT_GAME,
    *,
    limit: int = 20,
    offset: int = 0,
) -> list[dict[str, Any]]:
    pid = (player_id or "").strip()
    if not pid:
        return []
    game = (game or DEFAULT_GAME).strip().lower() or DEFAULT_GAME
    data = _request(
        "GET",
        f"/players/{pid}/matches",
        params={"game": game, "offset": offset, "limit": max(1, min(limit, 100))},
    )
    if not isinstance(data, dict):
        return []
    items = data.get("items")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def list_championships(
    game: str = DEFAULT_GAME,
    *,
    kind: str = "upcoming",
    offset: int = 0,
    limit: int = 10,
) -> list[dict[str, Any]]:
    game = (game or DEFAULT_GAME).strip().lower() or DEFAULT_GAME
    kind = (kind or "upcoming").strip().lower() or "upcoming"
    if kind not in ("all", "upcoming", "ongoing", "past"):
        kind = "upcoming"
    data = _request(
        "GET",
        "/championships",
        params={
            "game": game,
            "type": kind,
            "offset": max(0, offset),
            "limit": max(1, min(limit, 10)),
        },
    )
    if not isinstance(data, dict):
        return []
    items = data.get("items")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def championship_details(championship_id: str) -> dict[str, Any] | None:
    cid = (championship_id or "").strip()
    if not cid:
        return None
    data = _request("GET", f"/championships/{cid}")
    return data if isinstance(data, dict) else None


def match_status(match: dict[str, Any]) -> str:
    return str(match.get("status") or match.get("state") or "").strip().lower()


def match_id_of(match: dict[str, Any]) -> str:
    return str(match.get("match_id") or match.get("id") or "").strip()


def player_url(nickname: str) -> str:
    nick = (nickname or "").strip() or "unknown"
    return FACEIT_PLAYER_URL.format(nickname=nick)


def match_url(match_id: str, game: str = DEFAULT_GAME) -> str:
    mid = (match_id or "").strip()
    if not mid:
        return "https://www.faceit.com"
    g = (game or DEFAULT_GAME).strip().lower() or DEFAULT_GAME
    if g == "cs2":
        return FACEIT_MATCH_URL.format(match_id=mid)
    return f"https://www.faceit.com/en/{g}/room/{mid}"


def championship_url(championship_id: str) -> str:
    cid = (championship_id or "").strip()
    if not cid:
        return "https://www.faceit.com"
    return FACEIT_CHAMPIONSHIP_URL.format(championship_id=cid)


def health_probe() -> tuple[bool, str]:
    """Cheap check for /health/c/faceit. Returns (ok, detail)."""
    if not api_configured():
        return False, "FACEIT_API_KEY unset"
    try:
        data = _request("GET", "/games/cs2", timeout=10.0)
        if isinstance(data, dict) and data.get("game_id"):
            return True, "ok"
        return False, "unexpected response"
    except FaceitError as exc:
        return False, str(exc)[:120]
