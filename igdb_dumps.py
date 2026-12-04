"""IGDB CSV data dumps → local DB (partner feature).

Syncs every used dump endpoint about once a day.
Live Apicalypse calls for those datasets are replaced by local queries.
"""
from __future__ import annotations

import csv
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

_IGDB_DUMPS_URL = "https://api.igdb.com/v4/dumps"
_IGDB_EXTERNAL_STEAM = 1
_IGDB_EXTERNAL_TWITCH = 14
_SYNC_STALE_SEC = 20 * 3600
_BATCH = 2000
# A reset mid-transfer keeps the biggest dump from landing; retry before giving up.
_DOWNLOAD_ATTEMPTS = 3
_ENDPOINT_ATTEMPTS = 2
_sync_lock = threading.Lock()
_syncing = False

# endpoint → local table (+ optional import filter)
_ENDPOINT_TABLE = {
    "games": "igdb_games",
    "companies": "igdb_companies",
    "genres": "igdb_genres",
    "game_modes": "igdb_game_modes",
    "external_games": "igdb_external_twitch",
    "involved_companies": "igdb_involved",
    "covers": "igdb_covers",
    "artworks": "igdb_artworks",
    "release_dates": "igdb_release_dates",
    "platforms": "igdb_platforms",
}
# external_games dump also fills Steam mappings (same CSV pass).
_EXTERNAL_GAMES_STEAM_TABLE = "igdb_external_steam"

# All dump endpoints the bot uses — synced daily regardless of feature gates.
USED_ENDPOINTS = frozenset(_ENDPOINT_TABLE)

_ARRAY_RE = re.compile(r"[{}\s]")
_JOB_NAME = "igdb_dumps_sync"


def igdb_image_url(image_id: str, *, size: str = "cover_big_2x") -> str:
    mid = str(image_id or "").strip()
    if not mid:
        return ""
    return f"https://images.igdb.com/igdb/image/upload/t_{size}/{mid}.jpg"


def needed_endpoints(db: Any = None) -> set[str]:
    """All IGDB dump endpoints we keep locally (db ignored; kept for call sites)."""
    return set(USED_ENDPOINTS)


def _parse_long_array(raw: str) -> str:
    """Postgres-array CSV cell `{1,2}` → comma list `1,2`."""
    s = (raw or "").strip()
    if not s or s == "{}":
        return ""
    s = _ARRAY_RE.sub("", s)
    parts = [p for p in s.split(",") if p.isdigit()]
    return ",".join(parts)


def _parse_int(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _parse_bool(raw: str) -> bool:
    return (raw or "").strip().lower() in {"t", "true", "1", "yes"}


def _parse_ts(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def _auth_headers(twitch: Any) -> dict[str, str]:
    return {
        "Client-ID": twitch._igdb_headers()["Client-ID"],
        "Authorization": twitch._igdb_headers()["Authorization"],
        "Accept": "application/json",
    }


def _http_json(url: str, headers: dict[str, str]) -> Any:
    req = Request(url, headers=headers, method="GET")
    with urlopen(req, timeout=120) as resp:
        import json

        return json.load(resp)


def _download(url: str, dest: str) -> None:
    req = Request(url, method="GET")
    with urlopen(req, timeout=600) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)


def _is_transient_download_error(exc: BaseException) -> bool:
    """True for timeouts and connection-level failures (DNS, unreachable, reset).

    Same split as handlers.monitoring._is_transient_network_error, but for the
    urllib errors this module raises: TLS certificate failures are permanent.
    """
    import ssl
    import urllib.error

    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        return isinstance(reason, OSError) and not isinstance(reason, ssl.SSLError)
    return isinstance(exc, (TimeoutError, ConnectionError))


def _retry_wait(attempt: int) -> float:
    """Capped exponential wait, the same schedule as Twitch rate-limit retries."""
    from twitch import _transient_backoff_seconds

    return _transient_backoff_seconds(attempt)


def _dump_meta(twitch: Any, endpoint: str) -> tuple[str, int]:
    """Presigned dump URL and its updated_at (re-fetched per attempt: URLs expire)."""
    meta = _http_json(f"{_IGDB_DUMPS_URL}/{endpoint}", _auth_headers(twitch))
    if not isinstance(meta, dict) or not meta.get("s3_url"):
        raise RuntimeError(f"igdb dump meta missing s3_url for {endpoint}")
    return str(meta["s3_url"]), int(meta.get("updated_at") or 0)


def _download_dump(
    twitch: Any,
    endpoint: str,
    dest: str,
    *,
    s3_url: str,
    dump_updated: int,
) -> int:
    """Download one dump, retrying resets mid-transfer. Returns its updated_at."""
    for attempt in range(_DOWNLOAD_ATTEMPTS):
        try:
            _download(s3_url, dest)
            return dump_updated
        except Exception as exc:
            if attempt + 1 >= _DOWNLOAD_ATTEMPTS or not _is_transient_download_error(exc):
                raise
            wait = _retry_wait(attempt)
            logger.warning(
                "IGDB dump download interrupted endpoint=%s attempt=%s/%s retry in %.0fs: %s",
                endpoint,
                attempt + 1,
                _DOWNLOAD_ATTEMPTS,
                wait,
                type(exc).__name__,
            )
            time.sleep(wait)
            # _download reopens dest with "wb", so no partial bytes carry over;
            # the signed URL may expire while a large dump streams, so refresh it.
            s3_url, dump_updated = _dump_meta(twitch, endpoint)
    raise RuntimeError(f"igdb dump download failed for {endpoint}")


def _row_games(row: dict[str, str]) -> tuple | None:
    gid = _parse_int(row.get("id") or "")
    name = (row.get("name") or "").strip()
    if gid is None or gid <= 0 or not name:
        return None
    summary = (row.get("summary") or "").strip()
    slug = (row.get("slug") or "").strip().lower()
    return (
        gid,
        name,
        _parse_int(row.get("version_parent") or ""),
        _parse_ts(row.get("first_release_date") or ""),
        _parse_int(row.get("total_rating_count") or "") or 0,
        _parse_long_array(row.get("genres") or ""),
        _parse_long_array(row.get("game_modes") or ""),
        _parse_int(row.get("cover") or ""),
        summary,
        slug,
    )


def _row_named(row: dict[str, str]) -> tuple | None:
    gid = _parse_int(row.get("id") or "")
    name = (row.get("name") or "").strip()
    if gid is None or gid <= 0 or not name:
        return None
    return (gid, name)


def _external_uid_game(row: dict[str, str]) -> tuple[str, int] | None:
    uid = (row.get("uid") or "").strip()
    game_id = _parse_int(row.get("game") or "")
    if not uid or game_id is None or game_id <= 0:
        return None
    return (uid, game_id)


def _row_external_twitch(row: dict[str, str]) -> tuple | None:
    src = _parse_int(row.get("external_game_source") or "")
    cat = _parse_int(row.get("category") or "")
    if src != _IGDB_EXTERNAL_TWITCH and cat != _IGDB_EXTERNAL_TWITCH:
        url = (row.get("url") or "").lower()
        if "twitch.tv" not in url:
            return None
    return _external_uid_game(row)


def _row_external_steam(row: dict[str, str]) -> tuple | None:
    src = _parse_int(row.get("external_game_source") or "")
    cat = _parse_int(row.get("category") or "")
    if src != _IGDB_EXTERNAL_STEAM and cat != _IGDB_EXTERNAL_STEAM:
        url = (row.get("url") or "").lower()
        if "store.steampowered.com" not in url and "steamcommunity.com" not in url:
            return None
    parsed = _external_uid_game(row)
    if parsed is None:
        return None
    uid, game_id = parsed
    # Steam app ids are numeric; skip store package/bundle noise.
    if not uid.isdigit():
        return None
    return (uid, game_id)


def _row_involved(row: dict[str, str]) -> tuple | None:
    game_id = _parse_int(row.get("game") or "")
    company_id = _parse_int(row.get("company") or "")
    if game_id is None or company_id is None or game_id <= 0 or company_id <= 0:
        return None
    return (
        game_id,
        company_id,
        1 if _parse_bool(row.get("developer") or "") else 0,
        1 if _parse_bool(row.get("publisher") or "") else 0,
    )


def _row_image(row: dict[str, str]) -> tuple | None:
    iid = _parse_int(row.get("id") or "")
    game_id = _parse_int(row.get("game") or "")
    image_id = (row.get("image_id") or "").strip()
    if iid is None or iid <= 0 or not image_id:
        return None
    return (iid, game_id, image_id)


def _row_release_dates(row: dict[str, str]) -> tuple | None:
    rid = _parse_int(row.get("id") or "")
    game_id = _parse_int(row.get("game") or "")
    date = _parse_ts(row.get("date") or "")
    if rid is None or rid <= 0 or game_id is None or game_id <= 0 or date is None:
        return None
    platform_id = _parse_int(row.get("platform") or "") or 0
    human = (row.get("human") or "").strip()
    return (rid, game_id, platform_id, date, human)


_ROW_PARSERS: dict[str, Callable[[dict[str, str]], tuple | None]] = {
    "games": _row_games,
    "companies": _row_named,
    "genres": _row_named,
    "game_modes": _row_named,
    "external_games": _row_external_twitch,
    "involved_companies": _row_involved,
    "covers": _row_image,
    "artworks": _row_image,
    "release_dates": _row_release_dates,
    "platforms": _row_named,
}

_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "igdb_games": (
        "id",
        "name",
        "version_parent",
        "first_release_date",
        "total_rating_count",
        "genres",
        "game_modes",
        "cover_id",
        "summary",
        "slug",
    ),
    "igdb_companies": ("id", "name"),
    "igdb_genres": ("id", "name"),
    "igdb_game_modes": ("id", "name"),
    "igdb_external_twitch": ("twitch_uid", "game_id"),
    "igdb_external_steam": ("steam_uid", "game_id"),
    "igdb_involved": ("game_id", "company_id", "is_developer", "is_publisher"),
    "igdb_covers": ("id", "game_id", "image_id"),
    "igdb_artworks": ("id", "game_id", "image_id"),
    "igdb_release_dates": ("id", "game_id", "platform_id", "date", "human"),
    "igdb_platforms": ("id", "name"),
}


def _iter_csv_rows(path: str) -> Iterable[dict[str, str]]:
    # utf-8-sig: dumps may include BOM
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if isinstance(row, dict):
                yield {str(k): ("" if v is None else str(v)) for k, v in row.items()}


def sync_endpoint(db: Any, twitch: Any, endpoint: str) -> int:
    """Download one dump and merge into the local table. Returns row count."""
    if endpoint not in _ENDPOINT_TABLE:
        raise ValueError(f"unsupported igdb dump endpoint: {endpoint}")
    s3_url, dump_updated = _dump_meta(twitch, endpoint)
    table = _ENDPOINT_TABLE[endpoint]
    columns = _TABLE_COLUMNS[table]

    state = db.igdb_get_dump_state(endpoint)
    steam_ok = True
    if endpoint == "external_games":
        try:
            steam_ok = db.igdb_table_count(_EXTERNAL_GAMES_STEAM_TABLE) > 0
        except Exception:
            steam_ok = False
    if (
        state
        and int(state.get("dump_updated_at") or 0) == dump_updated
        and dump_updated > 0
        and db.igdb_table_count(table) > 0
        and steam_ok
    ):
        rows = int(state.get("row_count") or 0) or db.igdb_table_count(table)
        db.igdb_set_dump_state(endpoint, dump_updated, rows)
        logger.info(
            "IGDB dump unchanged endpoint=%s rows=%s dump_updated_at=%s",
            endpoint,
            rows,
            dump_updated,
        )
        return rows

    fd, path = tempfile.mkstemp(prefix=f"igdb_{endpoint}_", suffix=".csv")
    os.close(fd)
    started = time.monotonic()
    try:
        dump_updated = _download_dump(
            twitch, endpoint, path, s3_url=s3_url, dump_updated=dump_updated
        )

        if endpoint == "external_games":
            total = _sync_external_games(db, path)
        else:
            parser = _ROW_PARSERS[endpoint]

            def batches() -> Iterable[list[tuple]]:
                batch: list[tuple] = []
                for raw in _iter_csv_rows(path):
                    parsed = parser(raw)
                    if parsed is None:
                        continue
                    batch.append(parsed)
                    if len(batch) >= _BATCH:
                        yield batch
                        batch = []
                if batch:
                    yield batch

            total = db.igdb_replace_rows(table, columns, batches())

        db.igdb_set_dump_state(endpoint, dump_updated, total)
        logger.info(
            "IGDB dump synced endpoint=%s rows=%s took=%.1fs",
            endpoint,
            total,
            time.monotonic() - started,
        )
        return total
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _sync_external_games(db: Any, path: str) -> int:
    """Fill Twitch + Steam external maps from one external_games CSV."""
    twitch_cols = _TABLE_COLUMNS["igdb_external_twitch"]
    steam_cols = _TABLE_COLUMNS[_EXTERNAL_GAMES_STEAM_TABLE]

    def _split_batches(
        parser: Callable[[dict[str, str]], tuple | None],
    ) -> Iterable[list[tuple]]:
        batch: list[tuple] = []
        for raw in _iter_csv_rows(path):
            parsed = parser(raw)
            if parsed is None:
                continue
            batch.append(parsed)
            if len(batch) >= _BATCH:
                yield batch
                batch = []
        if batch:
            yield batch

    # Two passes over the same file — dump is large but avoids buffering both.
    twitch_n = db.igdb_replace_rows(
        "igdb_external_twitch", twitch_cols, _split_batches(_row_external_twitch)
    )
    steam_n = db.igdb_replace_rows(
        _EXTERNAL_GAMES_STEAM_TABLE, steam_cols, _split_batches(_row_external_steam)
    )
    logger.info(
        "IGDB external_games maps twitch=%s steam=%s",
        twitch_n,
        steam_n,
    )
    return twitch_n


def endpoints_due(db: Any, endpoints: set[str]) -> list[str]:
    """Endpoints that are missing or older than the stale window."""
    now = int(time.time())
    due: list[str] = []
    for ep in sorted(endpoints):
        state = db.igdb_get_dump_state(ep)
        if not state:
            due.append(ep)
            continue
        synced_at = int(state.get("synced_at") or 0)
        if now - synced_at >= _SYNC_STALE_SEC:
            due.append(ep)
            continue
        table = _ENDPOINT_TABLE[ep]
        if db.igdb_table_count(table) <= 0:
            due.append(ep)
            continue
        if ep == "external_games":
            try:
                if db.igdb_table_count(_EXTERNAL_GAMES_STEAM_TABLE) <= 0:
                    due.append(ep)
            except Exception:
                due.append(ep)
    return due

def is_igdb_sync_running() -> bool:
    """True while sync_needed holds the process-local dump sync lock."""
    return bool(_syncing)


def sync_needed(db: Any, twitch: Any, *, force: bool = False) -> dict[str, int]:
    """Sync all used dumps that are due (or all if force). Returns {endpoint: rows}."""
    global _syncing
    needed = needed_endpoints()
    due = sorted(needed) if force else endpoints_due(db, needed)
    if not due:
        return {}
    if not _sync_lock.acquire(blocking=False):
        logger.info("IGDB dump sync already running; skip")
        return {}
    _syncing = True
    out: dict[str, int] = {}
    started = time.monotonic()
    try:
        for ep in due:
            for attempt in range(_ENDPOINT_ATTEMPTS):
                try:
                    out[ep] = sync_endpoint(db, twitch, ep)
                    break
                except Exception as exc:
                    if attempt + 1 >= _ENDPOINT_ATTEMPTS:
                        logger.exception("IGDB dump sync failed endpoint=%s", ep)
                        break
                    wait = _retry_wait(attempt)
                    logger.warning(
                        "IGDB dump endpoint retry endpoint=%s attempt=%s/%s in %.0fs: %s",
                        ep,
                        attempt + 1,
                        _ENDPOINT_ATTEMPTS,
                        wait,
                        type(exc).__name__,
                    )
                    time.sleep(wait)
        logger.info(
            "IGDB dump sync done endpoints=%s took=%.1fs",
            len(out),
            time.monotonic() - started,
        )
        return out
    finally:
        _syncing = False
        _sync_lock.release()


async def sync_igdb_dumps_job(context: Any) -> None:
    db = context.application.bot_data["db"]
    twitch = context.application.bot_data["twitch"]

    def _run() -> dict[str, int]:
        return sync_needed(db, twitch)

    import asyncio

    result = await asyncio.to_thread(_run)
    if result:
        logger.info("IGDB dump job finished: %s", result)


def ensure_igdb_dump_job(job_queue: Any, db: Any) -> None:
    from handlers.background_jobs import ensure_repeating_job

    # Always on: refresh every used dump table about once a day.
    due = endpoints_due(db, needed_endpoints())
    first = 45.0 if due else 90.0
    ensure_repeating_job(
        job_queue,
        name=_JOB_NAME,
        callback=sync_igdb_dumps_job,
        interval=24 * 3600,
        first=first,
        enabled=True,
    )
