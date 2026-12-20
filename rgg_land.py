"""RGG Land public HTML client (live-alert placeholders).

No public API; scrape of public pages only. Soft-fail to «—».
Upgrade path: switch to an official JSON/feed if RGG ships one.
Do not extend into per-turn / drop / interaction push alerts without a new todo.

Permission (SoR — keep here if wording changes):
  Date: 2026-12-16
  Channel: Telegram DM
  From: @mar_light (Nuke, RGG)
  Quote: «тяни, если хочешь»
  Scope agreed: rare fetch for live-alert {rgg_*} placeholders (+ edit while live);
  category-change alerts when the in-progress RGG game changes (title has
  RGG/РГГ; Helix Just Chatting/Retro or empty; skip if Helix already fired a
  category change); game-cover may use IGDB art from «В процессе» in that same
  Helix case (completed-only → Helix cover); no stream category marks / VOD
  chapters from RGG; no per-turn / drop / interaction push alerts; cache;
  attribution; not affiliated.

Activation: fill {rgg_*} only when the Twitch stream title contains RGG or РГГ
(case-insensitive). Otherwise strip {rgg_*} from the template (as if unused) and
skip scrape / live-edit. Category-change-via-RGG uses the same title gate.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from html import unescape
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://rgg.land"
GAMES_PATH = "/games"
USER_AGENT = "twitchbot.games-rgg-placeholders/1.0 (+https://twitchbot.games)"

# Title markers that unlock {rgg_*} (Latin or Cyrillic).
_RGG_TITLE_RE = re.compile(r"(?:rgg|ргг)", re.IGNORECASE)
# Leaderboard cells often look like «My Friend Pedro (Steam)».
_RGG_PLATFORM_SUFFIX_RE = re.compile(
    r"\s*\((?:"
    r"steam|epic(?:\s*games(?:\s*store)?)?|egs|gog|"
    r"xbox(?:\s*(?:one|series)?(?:\s*[sx])?)?|playstation|ps[45]?|"
    r"nintendo(?:\s*switch)?|switch|"
    r"vk\s*play|vkplay|microsoft\s*store|itch\.?io|"
    r"origin|uplay|ubisoft(?:\s*connect)?|ea\s*app|battle\.?net|"
    r"amazon|mobile|android|ios|pc|console"
    r")\)\s*$",
    re.IGNORECASE,
)

RGG_PLACEHOLDERS: tuple[str, ...] = (
    "rgg_event",
    "rgg_game",
    "rgg_turn",
    "rgg_cell",
    "rgg_distance",
    "rgg_points",
    "rgg_rank",
    "rgg_url",
)

_EMPTY = "—"
_SESSION = requests.Session()
_SESSION.headers.update(
    {
        "Accept": "text/html,application/xhtml+xml",
        "User-Agent": USER_AGENT,
    }
)

# path → (expires_at, html_or_none)
_page_cache: dict[str, tuple[float, str | None]] = {}
_PAGE_TTL_SEC = 180.0
# After a timeout, retry soon. A 180 s negative cache blanks placeholders
# for the whole poll window even when the site is already back.
_PAGE_FAIL_TTL_SEC = 30.0

# leaderboard parse → (expires_at, event, rows_by_login)
_leaderboard_cache: tuple[float, str, dict[str, dict[str, str]]] | None = None
_parse_empty_warned_at = 0.0


@dataclass(frozen=True)
class RggPlayerSnapshot:
    login: str
    event: str = _EMPTY
    game: str = _EMPTY
    turn: str = _EMPTY
    cell: str = _EMPTY
    distance: str = _EMPTY
    points: str = _EMPTY
    rank: str = _EMPTY
    url: str = _EMPTY
    # True only when player page has aria-label «В процессе» with a game name.
    in_progress: bool = False

    def as_placeholders(self) -> dict[str, str]:
        return {
            "rgg_event": self.event or _EMPTY,
            "rgg_game": self.game or _EMPTY,
            "rgg_turn": self.turn or _EMPTY,
            "rgg_cell": self.cell or _EMPTY,
            "rgg_distance": self.distance or _EMPTY,
            "rgg_points": self.points or _EMPTY,
            "rgg_rank": self.rank or _EMPTY,
            "rgg_url": self.url or _EMPTY,
        }


def template_has_rgg_placeholder(template: str) -> bool:
    text = template or ""
    return any(f"{{{key}}}" in text for key in RGG_PLACEHOLDERS)


def stream_title_mentions_rgg(title: str | None) -> bool:
    """True if Twitch stream title contains RGG or РГГ (any case)."""
    return bool(_RGG_TITLE_RE.search(str(title or "")))


def normalize_rgg_game_title(name: str | None) -> str:
    """Strip empty/dash and trailing store tags for IGDB name lookup."""
    text = str(name or "").strip()
    if not text or text == _EMPTY:
        return ""
    while True:
        nxt = _RGG_PLATFORM_SUFFIX_RE.sub("", text).strip()
        if nxt == text:
            break
        text = nxt
    return text.strip(" -–—\t")


def strip_rgg_placeholders(template: str) -> str:
    """Remove {rgg_*} tokens so the alert reads as if they were never in the template."""
    out = template or ""
    for key in sorted(RGG_PLACEHOLDERS, key=len, reverse=True):
        out = out.replace(f"{{{key}}}", "")
    # Drop lines that only had RGG placeholders (now blank / whitespace).
    lines = out.splitlines(keepends=True)
    kept: list[str] = []
    for line in lines:
        if line.strip():
            kept.append(line)
        elif kept and kept[-1].endswith("\n"):
            # skip extra blank lines created by stripping
            continue
        elif not kept:
            continue
        else:
            kept.append(line)
    out = "".join(kept)
    # Tighten leftover " ·  · " / double spaces on a single line.
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"(?:[ \t]*·[ \t]*){2,}", " · ", out)
    out = re.sub(r"^[ \t]*·[ \t]*", "", out, flags=re.M)
    out = re.sub(r"[ \t]*·[ \t]*$", "", out, flags=re.M)
    return out.strip() + ("\n" if (template or "").endswith("\n") else "")


def player_card_url(login: str) -> str:
    slug = quote((login or "").strip().lower(), safe="_")
    return f"{BASE_URL}{GAMES_PATH}/{slug}" if slug else f"{BASE_URL}{GAMES_PATH}"


def empty_placeholders(*, login: str = "") -> dict[str, str]:
    url = player_card_url(login) if (login or "").strip() else _EMPTY
    out = {k: _EMPTY for k in RGG_PLACEHOLDERS}
    if url != _EMPTY:
        out["rgg_url"] = url
    return out


def _strip_tags(chunk: str) -> str:
    # Closing </script …> may carry spaces/attrs; comments may span lines / end --!>.
    text = re.sub(r"<script\b[^>]*>[\s\S]*?</script\b[^>]*>", " ", chunk, flags=re.I)
    text = re.sub(r"<!--[\s\S]*?--!?>", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _fetch_html(path: str, *, ttl: float = _PAGE_TTL_SEC) -> str | None:
    now = time.monotonic()
    cached = _page_cache.get(path)
    if cached and cached[0] > now:
        return cached[1]
    url = f"{BASE_URL}{path}"
    html: str | None = None
    try:
        resp = _SESSION.get(url, timeout=15.0)
        if resp.status_code == 200 and resp.text:
            html = resp.text
        else:
            logger.info(
                "RGG Land HTTP %s path=%s",
                resp.status_code,
                path,
            )
    except requests.RequestException as exc:
        logger.warning("RGG Land fetch failed path=%s err=%s", path, exc)
        stale = cached[1] if cached and cached[1] else None
        _page_cache[path] = (now + _PAGE_FAIL_TTL_SEC, stale)
        return stale
    _page_cache[path] = (now + ttl, html)
    return html


def _parse_event_name(html: str) -> str:
    m = re.search(r"<title>([^<]+)</title>", html, flags=re.I)
    if not m:
        return _EMPTY
    title = _strip_tags(m.group(1))
    if "|" in title:
        title = title.split("|", 1)[1].strip()
    # Drop trailing season-less noise
    if title.lower().startswith("таблица"):
        return _EMPTY
    return title or _EMPTY


def parse_leaderboard(html: str) -> tuple[str, dict[str, dict[str, str]]]:
    """Parse /games leaderboard HTML → (event_name, login_lower → fields)."""
    event = _parse_event_name(html)
    rows: dict[str, dict[str, str]] = {}
    # One data row: rank … twitch.tv/{login} … distance … points … game
    row_re = re.compile(
        r'<tr class="MuiTableRow-root[^"]*"[\s\S]*?'
        r"twitch\.tv/([A-Za-z0-9_]{2,25})"
        r"[\s\S]*?</tr>",
        flags=re.I,
    )
    for m in row_re.finditer(html):
        login = (m.group(1) or "").strip().lower()
        if not login:
            continue
        row_html = m.group(0)
        # Rank: first body1 number in the row (after optional live circle)
        rank = _EMPTY
        rm = re.search(
            r'MuiTypography-body1[^>]*>\s*(\d+)\s*<',
            row_html,
        )
        if rm:
            rank = rm.group(1)
        cells = re.findall(
            r'<td class="MuiTableCell-root[^"]*"[\s\S]*?</td>',
            row_html,
        )
        distance = points = game = _EMPTY
        if len(cells) >= 5:
            # 0 rank, 1 name, 2 distance, 3 points, 4 game
            distance = _strip_tags(cells[2]) or _EMPTY
            points = _strip_tags(cells[3]) or _EMPTY
            game = _strip_tags(cells[4]) or _EMPTY
        rows[login] = {
            "rank": rank,
            "distance": distance,
            "points": points,
            "game": game,
        }
    return event, rows


def parse_player_page(html: str) -> dict[str, str]:
    """Latest turn / cell / in-progress game from /games/{login}.

    ``game`` is filled only from aria-label «В процессе».
    ``in_progress`` is ``"1"`` when that game is present; ``completed_only`` is
    ``"1"`` when «Пройдено» exists and there is no in-progress game.
    """
    out = {
        "turn": _EMPTY,
        "cell": _EMPTY,
        "game": _EMPTY,
        "points": _EMPTY,
        "in_progress": "",
        "completed_only": "",
    }
    m = re.search(
        r"<h6[^>]*>\s*Ход\s*(?:<!--\s*-->\s*)?(\d+)\s*</h6>",
        html,
    )
    if not m:
        return out
    out["turn"] = m.group(1)
    rest = html[m.end() :]
    nxt = re.search(r"<h6[^>]*>", rest)
    block = rest[: nxt.start()] if nxt else rest[:4000]
    cm = re.search(r"Клетка:</p><p[^>]*>([^<]+)</p>", block)
    if cm:
        out["cell"] = _strip_tags(cm.group(1)) or _EMPTY
    pm = re.search(
        r"Баланс очков[\s\S]*?</p>\s*<p[^>]*>([^<]+)</p>",
        block,
    )
    if pm:
        out["points"] = _strip_tags(pm.group(1)) or _EMPTY
    has_completed = bool(re.search(r'aria-label="Пройдено"', block))
    im = re.search(r'aria-label="В процессе"([\s\S]{0,600})', block)
    if im:
        # Text nodes after the SVG until the next button/path
        chunk = im.group(1)
        # Prefer plain text between tags near the label
        texts = re.findall(r">([^<>]{2,80})<", chunk)
        cleaned: list[str] = []
        for t in texts:
            t = _strip_tags(t)
            if not t or t.startswith("M") and " " not in t:
                continue
            if t in {"path", "svg", "button"}:
                continue
            cleaned.append(t)
        if cleaned:
            # e.g. "My Friend Pedro" + "Steam"
            name = cleaned[0]
            if len(cleaned) > 1 and len(cleaned[1]) <= 12:
                name = f"{name} ({cleaned[1]})"
            out["game"] = name
            out["in_progress"] = "1"
    if has_completed and out["in_progress"] != "1":
        out["completed_only"] = "1"
    return out


def _get_leaderboard(
    *, force: bool = False
) -> tuple[str, dict[str, dict[str, str]]]:
    global _leaderboard_cache, _parse_empty_warned_at
    now = time.monotonic()
    if (
        not force
        and _leaderboard_cache is not None
        and _leaderboard_cache[0] > now
    ):
        return _leaderboard_cache[1], _leaderboard_cache[2]
    html = _fetch_html(GAMES_PATH, ttl=_PAGE_TTL_SEC)
    if not html and _leaderboard_cache is not None and _leaderboard_cache[2]:
        event, rows = _leaderboard_cache[1], _leaderboard_cache[2]
        _leaderboard_cache = (now + _PAGE_FAIL_TTL_SEC, event, rows)
        return event, rows
    event, rows = (_EMPTY, {})
    if html:
        event, rows = parse_leaderboard(html)
        if not rows and now - _parse_empty_warned_at > 3600.0:
            _parse_empty_warned_at = now
            logger.warning(
                "RGG Land leaderboard parse returned 0 rows "
                "(season layout change?); placeholders will be empty"
            )
    fail_ttl = _PAGE_FAIL_TTL_SEC if not html else _PAGE_TTL_SEC
    _leaderboard_cache = (now + fail_ttl, event, rows)
    return event, rows


def get_player_snapshot(
    login: str,
    *,
    need_turn_cell: bool = True,
) -> RggPlayerSnapshot:
    """Snapshot for placeholders; soft-fail when login is not in the season."""
    raw = (login or "").strip()
    key = raw.lower()
    url = player_card_url(raw) if key else _EMPTY
    if not key:
        return RggPlayerSnapshot(login="", url=_EMPTY)
    event, rows = _get_leaderboard()
    row = rows.get(key)
    if not row:
        # Still expose event + card URL when the season page loads
        return RggPlayerSnapshot(
            login=raw,
            event=event if event != _EMPTY else _EMPTY,
            url=url,
        )
    turn = cell = _EMPTY
    game = row.get("game") or _EMPTY
    points = row.get("points") or _EMPTY
    in_progress = False
    if need_turn_cell:
        ph = _fetch_html(f"{GAMES_PATH}/{quote(key, safe='_')}")
        if ph:
            detail = parse_player_page(ph)
            turn = detail.get("turn") or _EMPTY
            cell = detail.get("cell") or _EMPTY
            if detail.get("points") and detail["points"] != _EMPTY:
                points = detail["points"]
            # «В процессе» owns the current game; completed-only → not in progress.
            if detail.get("in_progress") == "1" and detail.get("game"):
                game = detail["game"]
                in_progress = True
            elif detail.get("completed_only") == "1":
                in_progress = False
    return RggPlayerSnapshot(
        login=raw,
        event=event,
        game=game,
        turn=turn,
        cell=cell,
        distance=row.get("distance") or _EMPTY,
        points=points,
        rank=row.get("rank") or _EMPTY,
        url=url,
        in_progress=in_progress,
    )


def placeholder_values(
    login: str,
    *,
    template: str = "",
) -> dict[str, str]:
    """Fill {rgg_*} for a Twitch login; only fetch player page if turn/cell needed."""
    text = template or ""
    need_detail = (
        "{rgg_turn}" in text
        or "{rgg_cell}" in text
        or not text  # full snapshot when caller wants everything
    )
    if text and not template_has_rgg_placeholder(text):
        return empty_placeholders(login=login)
    try:
        snap = get_player_snapshot(login, need_turn_cell=need_detail or not text)
        return snap.as_placeholders()
    except Exception:
        logger.warning(
            "RGG Land placeholders failed login=%s",
            (login or "")[:32],
            exc_info=True,
        )
        return empty_placeholders(login=login)


def clear_caches() -> None:
    """Test helper."""
    global _leaderboard_cache, _parse_empty_warned_at
    _page_cache.clear()
    _leaderboard_cache = None
    _parse_empty_warned_at = 0.0
