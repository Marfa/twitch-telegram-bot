"""GaugeDB Developer API client (Steam prices / players / summaries).

Docs: https://gaugedb.com/developers/docs
Auth: Authorization: Bearer <GAUGEDB_API_KEY>
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

import requests

from config import GAUGEDB_API_KEY, GAUGEDB_BASE_URL, GAUGEDB_DEFAULT_COUNTRY

logger = logging.getLogger(__name__)

_SESSION = requests.Session()
_SESSION.headers.update(
    {
        "Accept": "application/json",
        "User-Agent": "twitch-telegram-bot/gaugedb (+https://twitchbot.games)",
    }
)

_CACHE_TTL_SEC = 30 * 60
_summary_cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_prices_cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_cache_lock = threading.Lock()

_CURRENCY_SUFFIX = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "RUB": "₽",
    "UAH": "₴",
    "KZT": "₸",
    "TRY": "₺",
    "BRL": "R$",
    "JPY": "¥",
    "CNY": "¥",
    "KRW": "₩",
    "PLN": "zł",
}


class GaugeDBError(Exception):
    """GaugeDB API or config error."""


def api_configured() -> bool:
    return bool(GAUGEDB_API_KEY)


# Bot UI locale → Steam store country for regional prices.
_LANG_TO_COUNTRY: dict[str, str] = {
    "ru": "RU",
    "uk": "UA",
    "it": "IT",
    "es": "ES",
    "en": "US",
}


def default_country(*, lang: str | None = None) -> str:
    """Steam store country from the user's bot language.

    ``GAUGEDB_DEFAULT_COUNTRY`` is only a fallback when ``lang`` is empty/unknown.
    """
    code = str(lang or "").strip().lower().replace("_", "-")
    if code:
        primary = code.split("-", 1)[0]
        mapped = _LANG_TO_COUNTRY.get(primary)
        if mapped:
            return mapped
        for prefix, cc in _LANG_TO_COUNTRY.items():
            if code.startswith(prefix):
                return cc
    raw = (GAUGEDB_DEFAULT_COUNTRY or "").strip().upper()
    return raw or "US"


def _auth_headers() -> dict[str, str]:
    if not GAUGEDB_API_KEY:
        raise GaugeDBError("GAUGEDB_API_KEY is not set")
    return {"Authorization": f"Bearer {GAUGEDB_API_KEY}"}


def _request(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> Any:
    url = f"{GAUGEDB_BASE_URL.rstrip('/')}{path}"
    headers = _auth_headers()
    for attempt in range(3):
        try:
            resp = _SESSION.get(url, headers=headers, params=params, timeout=timeout)
        except requests.RequestException as exc:
            # Connect/read timeouts are retried; other transport errors stay fatal.
            if isinstance(exc, (requests.Timeout, requests.ConnectionError)) and attempt < 2:
                logger.warning(
                    "GaugeDB request failed path=%s attempt=%s err=%s",
                    path,
                    attempt + 1,
                    exc,
                )
                time.sleep(1.0 + attempt)
                continue
            logger.warning("GaugeDB request failed path=%s err=%s", path, exc)
            raise GaugeDBError(str(exc)) from exc
        if resp.status_code in (429, 503):
            retry = resp.headers.get("Retry-After")
            wait = float(retry) if retry and str(retry).replace(".", "", 1).isdigit() else 1.0 + attempt
            time.sleep(min(wait, 15.0))
            continue
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            logger.warning(
                "GaugeDB HTTP %s path=%s body=%s",
                resp.status_code,
                path,
                (resp.text or "")[:200],
            )
            raise GaugeDBError(f"GaugeDB HTTP {resp.status_code}")
        if not resp.content:
            return None
        return resp.json()
    raise GaugeDBError("GaugeDB rate limited")


def format_money(
    amount: int | None,
    currency: str | None,
    *,
    divisor: int = 100,
) -> str:
    if amount is None:
        return "—"
    try:
        n = int(amount)
        div = int(divisor) if int(divisor) > 0 else 100
    except (TypeError, ValueError):
        return "—"
    major = n / div
    cur = (currency or "").strip().upper() or "USD"
    if cur in ("JPY", "KRW"):
        text = f"{int(round(major)):,}".replace(",", " ")
    elif major == int(major):
        text = f"{int(major):,}".replace(",", " ")
    else:
        text = f"{major:,.2f}".replace(",", " ").replace(".", ",")
        # "1 234,50" style for RU-like; keep US-friendly for USD/EUR via suffix
        if cur in ("USD", "EUR", "GBP"):
            text = f"{major:,.2f}"
    suffix = _CURRENCY_SUFFIX.get(cur, cur)
    if suffix in ("$", "€", "£", "¥", "₩"):
        return f"{suffix}{text}" if cur != "BRL" else f"{suffix}{text}"
    return f"{text} {suffix}"


def format_price_data(price: dict[str, Any] | None, *, lang: str = "en") -> str:
    """Human price line from /prices or summary.price payload."""
    if not isinstance(price, dict):
        return "—"
    status = str(price.get("status") or "").strip().lower()
    if status in ("no_price",):
        return "Free" if not str(lang).lower().startswith("ru") else "Бесплатно"
    if status in ("not_saved", "unavailable", "app_not_saved"):
        return "—"
    if status and status not in ("priced", "ready", ""):
        # unknown status with amounts still try to format
        pass
    current = price.get("current")
    if current is None and status != "priced":
        return "—"
    divisor = int(price.get("amountDivisor") or 100)
    currency = price.get("currency")
    base = format_money(
        int(current) if current is not None else None,
        str(currency) if currency else None,
        divisor=divisor,
    )
    disc = price.get("discountPercent")
    try:
        disc_n = int(disc) if disc is not None else 0
    except (TypeError, ValueError):
        disc_n = 0
    if disc_n > 0:
        initial = price.get("initial")
        if initial is not None:
            was = format_money(int(initial), str(currency) if currency else None, divisor=divisor)
            from i18n import t as _t

            return f"{base} (−{disc_n}%, {_t('gaugedb_price_was', lang)} {was})"
        return f"{base} (−{disc_n}%)"
    return base


def format_discount(price: dict[str, Any] | None) -> str:
    if not isinstance(price, dict):
        return "—"
    disc = price.get("discountPercent")
    try:
        n = int(disc) if disc is not None else 0
    except (TypeError, ValueError):
        return "—"
    if n <= 0:
        return "—"
    return f"−{n}%"


def get_app_summary(
    app_id: str | int,
    *,
    country: str | None = None,
) -> dict[str, Any] | None:
    """GET /apps/{appId}/summary — cached."""
    if not api_configured():
        return None
    aid = str(app_id or "").strip()
    if not aid.isdigit():
        return None
    cc = (country or default_country()).strip().upper() or "US"
    key = (aid, cc)
    now = time.monotonic()
    with _cache_lock:
        hit = _summary_cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL_SEC:
            return hit[1]
    try:
        payload = _request(f"/apps/{aid}/summary", params={"country": cc})
    except GaugeDBError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    out = data if isinstance(data, dict) else None
    with _cache_lock:
        _summary_cache[key] = (now, out)
    return out


def get_batch_prices(
    app_ids: list[str | int],
    *,
    country: str | None = None,
) -> dict[str, dict[str, Any]]:
    """GET /apps/prices?ids=… — up to 50 ids. Returns appId(str) → price row."""
    if not api_configured():
        return {}
    ids: list[str] = []
    seen: set[str] = set()
    for raw in app_ids:
        aid = str(raw or "").strip()
        if not aid.isdigit() or aid in seen:
            continue
        seen.add(aid)
        ids.append(aid)
        if len(ids) >= 50:
            break
    if not ids:
        return {}
    cc = (country or default_country()).strip().upper() or "US"
    missing: list[str] = []
    out: dict[str, dict[str, Any]] = {}
    now = time.monotonic()
    with _cache_lock:
        for aid in ids:
            hit = _prices_cache.get((aid, cc))
            if hit and now - hit[0] < _CACHE_TTL_SEC:
                if hit[1] is not None:
                    out[aid] = hit[1]
            else:
                missing.append(aid)
    if missing:
        try:
            payload = _request(
                "/apps/prices",
                params={"ids": ",".join(missing), "country": cc},
            )
        except GaugeDBError:
            payload = None
        rows = []
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                rows = data.get("prices") or []
            elif isinstance(data, list):
                rows = data
        if isinstance(rows, list):
            with _cache_lock:
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    aid = str(row.get("appId") or "").strip()
                    if not aid:
                        continue
                    _prices_cache[(aid, cc)] = (now, row)
                    out[aid] = row
                for aid in missing:
                    if aid not in out:
                        _prices_cache[(aid, cc)] = (now, None)
    return out


def placeholder_values_from_summary(
    summary: dict[str, Any] | None,
    *,
    lang: str = "en",
    game_fallback: str = "—",
) -> dict[str, str]:
    """Map GaugeDB summary → alert template placeholders."""
    empty = {
        "steam_price": "—",
        "steam_discount": "—",
        "steam_players": "—",
        "steam_peak": "—",
        "gaugedb": game_fallback or "—",
        "gaugedb_url": "—",
    }
    if not isinstance(summary, dict):
        return empty
    price = summary.get("price") if isinstance(summary.get("price"), dict) else None
    players = summary.get("players") if isinstance(summary.get("players"), dict) else None
    url = str(summary.get("url") or "").strip()
    name = str(summary.get("name") or "").strip() or game_fallback or "—"
    empty["steam_price"] = format_price_data(price, lang=lang)
    empty["steam_discount"] = format_discount(price)
    if players:
        cur = players.get("current")
        peak = players.get("recordedPeak")
        if peak is None:
            peak = players.get("peak24h")
        if cur is not None:
            try:
                empty["steam_players"] = f"{int(cur):,}".replace(",", " ")
            except (TypeError, ValueError):
                empty["steam_players"] = str(cur)
        if peak is not None:
            try:
                empty["steam_peak"] = f"{int(peak):,}".replace(",", " ")
            except (TypeError, ValueError):
                empty["steam_peak"] = str(peak)
    empty["gaugedb"] = name
    empty["gaugedb_url"] = url if url.startswith("http") else "—"
    return empty


def steam_app_id_for_igdb_game(db: Any, igdb_game_id: int) -> str | None:
    """Resolve Steam App ID from local IGDB dump."""
    try:
        fn = getattr(db, "igdb_steam_app_id_for_game", None)
        if callable(fn):
            aid = fn(int(igdb_game_id))
            s = str(aid or "").strip()
            return s if s.isdigit() else None
    except Exception:
        logger.exception("igdb_steam_app_id_for_game failed game_id=%s", igdb_game_id)
    return None


def normalize_steam_id64(raw: str) -> str | None:
    """Return SteamID64 if ``raw`` looks like one."""
    s = (raw or "").strip()
    if re.fullmatch(r"[0-9]{17}", s):
        try:
            n = int(s)
        except ValueError:
            return None
        # Individual accounts (documented GaugeDB range).
        if 76561197960265728 <= n <= 76561202255233023:
            return s
    return None


def parse_steam_profile_input(raw: str) -> tuple[str, str] | None:
    """Parse user input into (kind, value).

    kind is ``steamid`` (17-digit) or ``vanity`` (custom URL slug).
    """
    text = (raw or "").strip()
    if not text:
        return None
    sid = normalize_steam_id64(text)
    if sid:
        return ("steamid", sid)
    m = re.search(
        r"(?:https?://)?(?:www\.)?steamcommunity\.com/(profiles|id)/([^/?#\s]+)",
        text,
        flags=re.IGNORECASE,
    )
    if m:
        kind, value = m.group(1).lower(), m.group(2).strip()
        if kind == "profiles":
            sid = normalize_steam_id64(value)
            return ("steamid", sid) if sid else None
        slug = value.strip("/")
        if slug and re.fullmatch(r"[A-Za-z0-9_-]{2,64}", slug):
            return ("vanity", slug)
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{2,64}", text):
        return ("vanity", text)
    return None


def resolve_steam_id64(raw: str, *, timeout: float = 15.0) -> str | None:
    """Resolve SteamID64 from ID, profile URL, or vanity via public Steam XML."""
    parsed = parse_steam_profile_input(raw)
    if not parsed:
        return None
    kind, value = parsed
    if kind == "steamid":
        return value
    url = f"https://steamcommunity.com/id/{value}/?xml=1"
    try:
        resp = _SESSION.get(url, timeout=timeout)
    except requests.RequestException as exc:
        logger.warning("Steam vanity resolve failed vanity=%s err=%s", value, exc)
        return None
    if resp.status_code >= 400 or not resp.content:
        return None
    body = resp.text or ""
    m = re.search(r"<steamID64>(\d{17})</steamID64>", body)
    if not m:
        return None
    return normalize_steam_id64(m.group(1))


def get_player(steam_id: str | int) -> dict[str, Any] | None:
    """GET /players/{steamId} — profile + status (ready/private/…)."""
    if not api_configured():
        return None
    sid = normalize_steam_id64(str(steam_id or ""))
    if not sid:
        return None
    try:
        payload = _request(f"/players/{sid}")
    except GaugeDBError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else None


def get_player_games_page(
    steam_id: str | int,
    *,
    country: str | None = None,
    limit: int = 100,
    offset: int = 0,
    snapshot: str | None = None,
    sort: str = "appId",
    filter: str = "all",
) -> dict[str, Any] | None:
    """GET /players/{steamId}/games — one page of owned games."""
    if not api_configured():
        return None
    sid = normalize_steam_id64(str(steam_id or ""))
    if not sid:
        return None
    lim = max(1, min(int(limit), 200))
    off = max(0, int(offset))
    params: dict[str, Any] = {
        "country": (country or default_country()).strip().upper() or "US",
        "limit": lim,
        "offset": off,
        "sort": sort or "appId",
        "filter": filter or "all",
    }
    if off > 0:
        snap = (snapshot or "").strip().lower()
        if not re.fullmatch(r"[a-f0-9]{64}", snap):
            return None
        params["snapshot"] = snap
    try:
        payload = _request(f"/players/{sid}/games", params=params, timeout=45.0)
    except GaugeDBError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else None


def get_player_wishlist(steam_id: str | int) -> dict[str, Any] | None:
    """GET /players/{steamId}/wishlist — public Steam wishlist with priorities."""
    if not api_configured():
        return None
    sid = normalize_steam_id64(str(steam_id or ""))
    if not sid:
        return None
    try:
        payload = _request(f"/players/{sid}/wishlist", timeout=45.0)
    except GaugeDBError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else None


def _wishlist_priority_sort_key(row: dict[str, Any], index: int) -> tuple[int, int, int]:
    """Priority 1 is highest; priority 0 (unranked) sorts last. Stable via index."""
    try:
        priority = int(row.get("priority") or 0)
    except (TypeError, ValueError):
        priority = 0
    if priority <= 0:
        return (1, 0, index)
    return (0, priority, index)


def iter_player_wishlist(
    steam_id: str | int,
    *,
    max_games: int = 5000,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch the public wishlist in Steam priority order. Returns (status, games).

    ``status`` mirrors GaugeDB ``data.status`` (ready/private/…). A private
    wishlist has ``games`` set to null and is reported as ``private``.

    GaugeDB already returns games in priority order; we re-apply the same rule
    (priority 1 highest, 0 unranked last) so callers can rely on list order.
    Only treat removals when status is ``ready`` — private/errors must not prune.
    """
    sid = normalize_steam_id64(str(steam_id or ""))
    if not sid or not api_configured():
        return ("unavailable", [])
    data = get_player_wishlist(sid)
    if not isinstance(data, dict):
        return ("unavailable", [])
    status = str(data.get("status") or "unavailable").strip().lower() or "unavailable"
    if status != "ready":
        return (status, [])
    rows = data.get("games")
    if not isinstance(rows, list):
        return (status, [])
    cap = max(1, int(max_games))
    games = [
        row
        for row in rows
        if isinstance(row, dict) and row.get("appId") is not None
    ]
    indexed = list(enumerate(games))
    indexed.sort(key=lambda pair: _wishlist_priority_sort_key(pair[1], pair[0]))
    ordered = [row for _, row in indexed][:cap]
    return ("ready", ordered)


def iter_player_games(
    steam_id: str | int,
    *,
    country: str | None = None,
    page_size: int = 200,
    max_games: int = 2000,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch owned games pages. Returns (status, games).

    status mirrors GaugeDB ``data.status`` (ready/private/…).
    """
    sid = normalize_steam_id64(str(steam_id or ""))
    if not sid or not api_configured():
        return ("unavailable", [])
    games: list[dict[str, Any]] = []
    offset = 0
    snapshot: str | None = None
    status = "unavailable"
    cap = max(1, int(max_games))
    while len(games) < cap:
        page = get_player_games_page(
            sid,
            country=country,
            limit=min(page_size, cap - len(games)),
            offset=offset,
            snapshot=snapshot,
        )
        if not isinstance(page, dict):
            break
        status = str(page.get("status") or "unavailable").strip().lower() or "unavailable"
        if status in ("private", "unavailable", "unconfigured", "not_saved", "not_found", "rate_limited"):
            return (status, [])
        rows = page.get("games")
        if not isinstance(rows, list):
            break
        for row in rows:
            if isinstance(row, dict) and row.get("appId") is not None:
                games.append(row)
                if len(games) >= cap:
                    break
        pag = page.get("pagination") if isinstance(page.get("pagination"), dict) else {}
        snapshot = str(pag.get("snapshot") or snapshot or "") or None
        next_off = pag.get("nextOffset")
        if next_off is None:
            break
        try:
            offset = int(next_off)
        except (TypeError, ValueError):
            break
        if offset < 0:
            break
    return (status, games)
