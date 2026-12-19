"""Game giveaways digest (GamerPower + ITAD)."""
from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import ContextTypes, ConversationHandler

import beta as beta_features
from bot_helpers import _menu, _pulse_wizard_keyboard, reply_chat_id
from db import Database
from db.models import GiveawayCatalogEntry
from giveaway_sources import (
    PLATFORM_IDS,
    STORE_IDS,
    GiveawayOffer,
    attribution_html,
    claim_url_or_search,
    fetch_active_giveaways,
    fetch_deals,
)
from i18n import DEFAULT_LOCALE, gaugedb_attribution, igdb_attribution, t
from igdb_dumps import igdb_image_url
from game_card import (
    GameCardFields,
    build_game_card_html,
    genre_line,
    year_from_unix,
)
from request_progress import request_progress

logger = logging.getLogger(__name__)

GIVEAWAYS_BETA_ID = "giveaways-alerts"
GIVEAWAYS_DISCOUNT = 1  # ConversationHandler state: await cut %
_PAGE_SIZE = 5
# Daily digest slot: 10:00 Europe/Moscow.
GIVEAWAYS_DIGEST_TIME_UTC = dt_time(7, 0, tzinfo=timezone.utc)
_CATALOG_MAX_AGE_SEC = 24 * 3600
_BROWSE_KEY = "giveaways_browse"


def latest_giveaways_digest_slot(now: datetime | None = None) -> datetime:
    """Most recent daily digest slot at or before ``now`` (UTC)."""
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    else:
        instant = instant.astimezone(timezone.utc)
    slot_today = datetime.combine(instant.date(), GIVEAWAYS_DIGEST_TIME_UTC)
    if instant >= slot_today:
        return slot_today
    return slot_today - timedelta(days=1)


def giveaways_digest_due(last_digest_at: int, *, now: datetime | None = None) -> bool:
    """True when this owner has not been processed since the latest daily slot."""
    if not last_digest_at:
        return True
    slot = latest_giveaways_digest_slot(now)
    return int(last_digest_at) < int(slot.timestamp())


def giveaways_feature_available(db: Database, user_id: int) -> bool:
    return beta_features.is_enabled(db, user_id, GIVEAWAYS_BETA_ID)


def _user_lang(db: Database, user_id: int) -> str:
    return db.get_user_locale(user_id) or DEFAULT_LOCALE


def _prefs_or_empty(db: Database, owner_id: int):
    from db.models import GiveawaysPrefs

    p = db.get_giveaways_prefs(owner_id)
    if p:
        return p
    return GiveawaysPrefs(
        owner_id=owner_id,
        stores=[],
        platforms=[],
        digest_enabled=False,
        first_digest_sent=False,
        last_digest_at=0,
        deal_cut_min=None,
    )


def _store_label(lang: str, store_id: str) -> str:
    key = f"giveaway_store_{store_id}"
    label = t(key, lang)
    return label if label != key else store_id


def _platform_label(lang: str, platform_id: str) -> str:
    key = f"giveaway_platform_{platform_id}"
    label = t(key, lang)
    return label if label != key else platform_id


def giveaways_hub_keyboard(
    lang: str,
    *,
    digest_enabled: bool,
    show_fresh: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t("giveaways_btn_stores", lang),
                callback_data="gv:stores",
            )
        ],
        [
            InlineKeyboardButton(
                t("giveaways_btn_platforms", lang),
                callback_data="gv:platforms",
            )
        ],
        [
            InlineKeyboardButton(
                t("giveaways_btn_discount", lang),
                callback_data="gv:discount",
            )
        ],
    ]
    rows.append(
        [
            InlineKeyboardButton(
                t("giveaways_btn_steam_import", lang),
                callback_data="gv:steam",
            )
        ]
    )
    if digest_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    t("giveaways_btn_disable", lang),
                    callback_data="gv:disable",
                )
            ]
        )
    if show_fresh:
        rows.append(
            [
                InlineKeyboardButton(
                    t("giveaways_btn_fresh", lang),
                    callback_data="gv:fresh",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("giveaways_btn_watch", lang),
                callback_data="gv:watch",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("giveaways_btn_back", lang),
                callback_data="gv:close",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def _discount_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("giveaways_discount_clear", lang),
                    callback_data="gv:discount:clear",
                )
            ],
            [
                InlineKeyboardButton(
                    t("giveaways_btn_back", lang),
                    callback_data="gv:hub",
                )
            ],
        ]
    )


def _checkbox_list_keyboard(
    lang: str,
    *,
    kind: str,
    ids: list[str],
    selected: set[str],
    label_fn,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for sid in ids:
        mark = "✅ " if sid in selected else "⬜️ "
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark}{label_fn(lang, sid)}",
                    callback_data=f"gv:{kind}:toggle:{sid}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("giveaways_select_all", lang),
                callback_data=f"gv:{kind}:all",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("giveaways_done", lang),
                callback_data=f"gv:{kind}:done",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("giveaways_btn_back", lang),
                callback_data="gv:hub",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def _card_keyboard(
    lang: str,
    *,
    claim_url: str,
    igdb_game_id: int | None,
    show_more_offset: int | None = None,
) -> InlineKeyboardMarkup:
    row: list[InlineKeyboardButton] = []
    url = (claim_url or "").strip()
    if url.startswith(("http://", "https://")):
        row.append(
            InlineKeyboardButton(
                t("giveaways_go_store", lang),
                url=url,
            )
        )
    if igdb_game_id:
        row.append(
            InlineKeyboardButton(
                t("giveaways_find_streams", lang),
                callback_data=f"gv:streams:{igdb_game_id}",
            )
        )
    rows: list[list[InlineKeyboardButton]] = []
    if row:
        rows.append(row)
    if show_more_offset is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    t("giveaways_show_more", lang),
                    callback_data=f"gv:more:{int(show_more_offset)}",
                )
            ]
        )
    return InlineKeyboardMarkup(rows) if rows else InlineKeyboardMarkup([])


def _details_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("giveaways_details", lang),
                    callback_data="gv:details",
                )
            ]
        ]
    )


def _callback_alert_thread_id(query: Any) -> int | None:
    """Thread of the digest/card message (alert topics), else None = General."""
    msg = getattr(query, "message", None) if query else None
    if msg is None:
        return None
    tid = getattr(msg, "message_thread_id", None)
    if tid is None:
        return None
    try:
        tid_i = int(tid)
    except (TypeError, ValueError):
        return None
    from dm_topics import GENERAL_TOPIC_ID

    if tid_i == GENERAL_TOPIC_ID:
        return None
    return tid_i


def _store_browse(
    application: Any,
    user_id: int,
    entries: list[GiveawayCatalogEntry],
    lang: str,
) -> list[GiveawayCatalogEntry]:
    """Store browse list; return the same list object so page enrich sticks."""
    stored = list(entries)
    application.bot_data.setdefault(_BROWSE_KEY, {})[int(user_id)] = {
        "entries": stored,
        "lang": lang,
    }
    return stored


def _load_browse(
    application: Any, user_id: int
) -> tuple[list[GiveawayCatalogEntry], str] | None:
    raw = (application.bot_data.get(_BROWSE_KEY) or {}).get(int(user_id))
    if not isinstance(raw, dict):
        return None
    entries = raw.get("entries")
    if not isinstance(entries, list) or not entries:
        return None
    lang = str(raw.get("lang") or DEFAULT_LOCALE)
    return entries, lang


@dataclass
class _Enriched:
    offer: GiveawayOffer
    igdb_id: int | None
    name: str
    year: str
    publisher: str
    developer: str
    genre: str
    summary: str
    cover_url: str
    steam_price: str = ""


def catalog_entry_to_offer(entry: GiveawayCatalogEntry) -> GiveawayOffer:
    return GiveawayOffer(
        source=entry.source,
        external_id=entry.external_id,
        title=entry.title,
        store_id=entry.store_id,
        platform_ids=entry.platform_ids,
        claim_url=entry.claim_url,
        start_at=entry.start_at,
        end_at=entry.end_at,
        description=entry.description,
        image_url=entry.image_url,
        dedupe_key=entry.dedupe_key,
        cut=entry.cut,
    )


def filter_catalog_entries(
    entries: list[GiveawayCatalogEntry],
    *,
    stores: set[str],
    platforms: set[str],
) -> list[GiveawayCatalogEntry]:
    if not stores or not platforms:
        return []
    out: list[GiveawayCatalogEntry] = []
    for e in entries:
        if e.store_id not in stores:
            continue
        if not (set(e.platform_ids) & platforms):
            continue
        out.append(e)
    return out


def _clean_title_for_search(title: str) -> str:
    import re

    s = re.sub(r"\s*\(.*?\)\s*", " ", title or "")
    s = re.sub(
        r"\b(giveaway|key|free|steam|epic|gog)\b",
        " ",
        s,
        flags=re.I,
    )
    return " ".join(s.split()).strip() or (title or "").strip()


def _year_from_unix(ts: Any) -> str:
    return year_from_unix(ts)


def _enrich_offer_base(db: Database, offer: GiveawayOffer) -> GiveawayCatalogEntry:
    """IGDB enrich once for the daily snapshot (no locale / DeepL)."""
    q = _clean_title_for_search(offer.title)
    igdb_id: int | None = None
    name = offer.title
    year = ""
    publisher = ""
    developer = ""
    summary = ""
    cover_url = offer.image_url
    try:
        hits = db.igdb_search_games_by_name(q, limit=5) if q else []
    except Exception:
        logger.exception("giveaway igdb search failed title=%s", offer.title[:80])
        hits = []
    if hits:
        hit = hits[0]
        igdb_id = int(hit.get("id") or 0) or None
        name = str(hit.get("name") or offer.title).strip() or offer.title
        year = _year_from_unix(hit.get("first_release_date"))
        if igdb_id:
            publisher, developer = db.igdb_publisher_developer_names(igdb_id)
            game = db.igdb_game_by_id(igdb_id) or {}
            summary = str(game.get("summary") or "").strip()
            mid = db.igdb_cover_image_id_for_game(igdb_id)
            if mid:
                cover_url = igdb_image_url(mid)
    if not summary:
        summary = (offer.description or "")[:800]
    return GiveawayCatalogEntry(
        source=offer.source,
        external_id=offer.external_id,
        title=offer.title,
        store_id=offer.store_id,
        platform_ids=tuple(offer.platform_ids),
        claim_url=offer.claim_url,
        start_at=offer.start_at,
        end_at=offer.end_at,
        description=offer.description,
        image_url=offer.image_url,
        dedupe_key=offer.dedupe_key,
        igdb_id=igdb_id,
        name=name,
        year=year,
        publisher=publisher,
        developer=developer,
        summary=summary,
        cover_url=cover_url or "",
        refreshed_at=0,
        cut=offer.cut,
    )


def _enriched_from_catalog(
    db: Database, entry: GiveawayCatalogEntry, lang: str
) -> _Enriched:
    from twitch import localize_igdb_summary

    summary = entry.summary
    # Translate any English blurb (IGDB or store description), not only when matched.
    if summary:
        summary = localize_igdb_summary(summary, lang, db=db)
    genre = genre_line(db, entry.igdb_id) if entry.igdb_id else ""
    return _Enriched(
        offer=catalog_entry_to_offer(entry),
        igdb_id=entry.igdb_id,
        name=entry.name or entry.title,
        year=entry.year,
        publisher=entry.publisher,
        developer=entry.developer,
        genre=genre,
        summary=summary if summary != "—" else "",
        cover_url=entry.cover_url,
        steam_price="",
    )


def _attach_steam_prices(
    db: Database, items: list[_Enriched], *, lang: str
) -> bool:
    """Fill steam_price via GaugeDB batch prices. Returns True if any set."""
    import gaugedb as gaugedb_mod

    if not gaugedb_mod.api_configured() or not items:
        return False
    country = gaugedb_mod.default_country(lang=lang)
    id_by_item: list[str | None] = []
    wanted: list[str] = []
    for item in items:
        aid = None
        if item.igdb_id:
            aid = gaugedb_mod.steam_app_id_for_igdb_game(db, int(item.igdb_id))
        id_by_item.append(aid)
        if aid:
            wanted.append(aid)
    if not wanted:
        return False
    prices = gaugedb_mod.get_batch_prices(wanted, country=country)
    used = False
    for item, aid in zip(items, id_by_item):
        if not aid:
            continue
        row = prices.get(aid)
        if not row:
            continue
        line = gaugedb_mod.format_price_data(row, lang=lang)
        if line and line != "—":
            item.steam_price = line
            used = True
    return used


def rebuild_giveaways_catalog_sync(db: Database) -> list[GiveawayCatalogEntry]:
    """Fetch GP/ITAD into a raw snapshot; IGDB enrich happens per browse page."""
    offers = fetch_active_giveaways(force=True)
    now = int(time.time())
    # Negative refreshed_at = catalog age (ABS) without IGDB enrich yet.
    stamp = -max(1, now)
    entries = [_raw_catalog_entry_from_offer(o) for o in offers]
    for e in entries:
        e.refreshed_at = stamp
    db.replace_giveaways_catalog(entries)
    logger.info("giveaways catalog rebuilt entries=%s (lazy igdb)", len(entries))
    return entries


async def ensure_giveaways_catalog(
    db: Database, *, force: bool = False
) -> list[GiveawayCatalogEntry]:
    if not force:
        entries = db.list_giveaways_catalog()
        age = int(time.time()) - int(db.giveaways_catalog_refreshed_at() or 0)
        if entries and age < _CATALOG_MAX_AGE_SEC:
            return entries
    return await asyncio.to_thread(rebuild_giveaways_catalog_sync, db)


def _format_dates(offer: GiveawayOffer, lang: str) -> str:
    start = (offer.start_at or "").strip()
    end = (offer.end_at or "").strip()
    if end.upper() in ("N/A", "NONE", ""):
        end = t("giveaways_date_open", lang)
    if start and end:
        return f"{start} — {end}"
    return start or end or "—"


def _store_value_html(item: _Enriched, lang: str) -> str:
    """Store name as a text link (survives Forward; inline keyboards do not)."""
    label = _store_label(lang, item.offer.store_id)
    if not label:
        return ""
    url = (claim_url_or_search(item.offer) or "").strip()
    if url.startswith(("http://", "https://")):
        return (
            f'<a href="{html.escape(url, quote=True)}">'
            f"{html.escape(label)}</a>"
        )
    return html.escape(label)


def _discount_display(offer: GiveawayOffer) -> str:
    """Free giveaways → 100%; ITAD deals → their cut (including 100)."""
    cut = offer.cut
    if cut is None:
        return "100%"
    try:
        n = int(cut)
    except (TypeError, ValueError):
        return "100%"
    if n < 0:
        return "100%"
    return f"{min(100, n)}%"


def _build_card_html(item: _Enriched, lang: str, *, footer: str = "") -> str:
    plat_parts = [
        _platform_label(lang, pid) for pid in item.offer.platform_ids
    ]
    plats = ", ".join(plat_parts) if plat_parts else ""
    fields = GameCardFields(
        name=item.name,
        year=item.year,
        genre=item.genre,
        publisher=item.publisher,
        developer=item.developer,
        platforms=plats,
        dates=_format_dates(item.offer, lang),
        dates_key="giveaways_dates",
        discount=_discount_display(item.offer),
        steam_price=item.steam_price,
        summary=item.summary,
        store_html=_store_value_html(item, lang),
    )
    return build_game_card_html(fields, lang, footer=footer)


async def _send_one_card(
    bot: Any,
    chat_id: int,
    item: _Enriched,
    lang: str,
    *,
    footer: str = "",
    show_more_offset: int | None = None,
    message_thread_id: int | None = None,
) -> None:
    body = _build_card_html(item, lang, footer=footer)
    markup = _card_keyboard(
        lang,
        claim_url=claim_url_or_search(item.offer),
        igdb_game_id=item.igdb_id,
        show_more_offset=show_more_offset,
    )
    thread_kwargs: dict[str, Any] = {}
    if message_thread_id is not None:
        thread_kwargs["message_thread_id"] = message_thread_id
    if item.cover_url:
        try:
            await bot.send_photo(
                chat_id,
                photo=item.cover_url,
                caption=body,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                **thread_kwargs,
            )
            return
        except BadRequest:
            logger.info("giveaways cover send failed title=%s", item.name[:60])
    await bot.send_message(
        chat_id,
        body,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
        **thread_kwargs,
    )


def _merge_catalog_prefer_giveaway(
    free: list[GiveawayCatalogEntry], deals: list[GiveawayCatalogEntry]
) -> list[GiveawayCatalogEntry]:
    by_key: dict[str, GiveawayCatalogEntry] = {}
    for e in deals:
        by_key[e.dedupe_key] = e
    for e in free:
        by_key[e.dedupe_key] = e
    return sorted(
        by_key.values(),
        key=lambda e: (e.start_at or "", e.cut or 0, e.title),
        reverse=True,
    )


def _raw_catalog_entry_from_offer(offer: GiveawayOffer) -> GiveawayCatalogEntry:
    """Lightweight row for browse; IGDB enrich happens per page on send."""
    # Keep cut off the summary/description so the card does not show it twice.
    summary = ""
    if offer.source != "itad_deal":
        summary = (offer.description or "")[:800]
    elif offer.description and not str(offer.description).strip().startswith("−"):
        summary = (offer.description or "")[:800]
    return GiveawayCatalogEntry(
        source=offer.source,
        external_id=offer.external_id,
        title=offer.title,
        store_id=offer.store_id,
        platform_ids=tuple(offer.platform_ids),
        claim_url=offer.claim_url,
        start_at=offer.start_at,
        end_at=offer.end_at,
        description=offer.description if offer.source != "itad_deal" else "",
        image_url=offer.image_url,
        dedupe_key=offer.dedupe_key,
        igdb_id=None,
        name=offer.title,
        year="",
        publisher="",
        developer="",
        summary=summary,
        cover_url=offer.image_url or "",
        refreshed_at=0,
        cut=offer.cut,
    )


def _needs_igdb_enrich(entry: GiveawayCatalogEntry) -> bool:
    # <=0: raw deal (0) or catalog snapshot (−timestamp). >0: already enriched.
    return int(entry.refreshed_at or 0) <= 0


def _enrich_entry_igdb(db: Database, entry: GiveawayCatalogEntry) -> GiveawayCatalogEntry:
    if not _needs_igdb_enrich(entry):
        return entry
    enriched = _enrich_offer_base(db, catalog_entry_to_offer(entry))
    stamp = abs(int(entry.refreshed_at or 0)) or int(time.time())
    enriched.refreshed_at = max(1, stamp)
    enriched.cut = entry.cut
    return enriched


def _enrich_browse_page(
    db: Database, entries: list[GiveawayCatalogEntry], offset: int, limit: int
) -> None:
    """IGDB-enrich one page in place (for Show more / first batch)."""
    if offset < 0:
        offset = 0
    end = min(len(entries), offset + max(0, limit))
    for i in range(offset, end):
        if _needs_igdb_enrich(entries[i]):
            entries[i] = _enrich_entry_igdb(db, entries[i])


def _deals_entries_sync(
    *,
    cut_min: int,
    stores: set[str],
    platforms: set[str],
    country: str,
) -> list[GiveawayCatalogEntry]:
    offers = fetch_deals(
        cut_min,
        stores=stores,
        platforms=platforms,
        country=country,
    )
    return [_raw_catalog_entry_from_offer(o) for o in offers]


async def _entries_for_prefs(
    db: Database,
    prefs: Any,
    lang: str,
    *,
    catalog: list[GiveawayCatalogEntry] | None = None,
) -> list[GiveawayCatalogEntry]:
    if catalog is None:
        catalog = await ensure_giveaways_catalog(db)
    free = filter_catalog_entries(
        catalog,
        stores=set(prefs.stores),
        platforms=set(prefs.platforms),
    )
    cut = prefs.deal_cut_min
    if cut is None or not (0 <= int(cut) <= 99):
        return free
    country = "RU" if str(lang or "").startswith("ru") else "US"
    deals = await asyncio.to_thread(
        _deals_entries_sync,
        cut_min=int(cut),
        stores=set(prefs.stores),
        platforms=set(prefs.platforms),
        country=country,
    )
    return _merge_catalog_prefer_giveaway(free, deals)


async def _send_cards_batch(
    bot: Any,
    chat_id: int,
    *,
    db: Database,
    entries: list[GiveawayCatalogEntry],
    lang: str,
    offset: int = 0,
    message_thread_id: int | None = None,
) -> int:
    """Send up to _PAGE_SIZE cards from offset; 'Show more' on the last if needed."""
    if offset < 0:
        offset = 0
    if offset >= len(entries):
        return 0
    # Enrich only this page (ITAD deals); free catalog rows already enriched.
    await asyncio.to_thread(
        _enrich_browse_page, db, entries, offset, _PAGE_SIZE
    )
    chunk = entries[offset : offset + _PAGE_SIZE]
    next_offset = offset + len(chunk)
    has_more = next_offset < len(entries)
    used_gp = any(e.source == "gamerpower" for e in entries)
    used_itad = any(e.source in ("itad", "itad_deal") for e in entries)
    attr = attribution_html(used_gp=used_gp, used_itad=used_itad)
    items = [_enriched_from_catalog(db, e, lang) for e in chunk]
    used_gaugedb = await asyncio.to_thread(_attach_steam_prices, db, items, lang=lang)
    footer_parts = [attr, igdb_attribution(lang)]
    if used_gaugedb:
        footer_parts.append(gaugedb_attribution(lang))
    footer = " · ".join(p for p in footer_parts if p)
    for idx, item in enumerate(items):
        is_last = idx == len(items) - 1
        await _send_one_card(
            bot,
            chat_id,
            item,
            lang,
            footer=footer if is_last and not has_more else "",
            show_more_offset=next_offset if is_last and has_more else None,
            message_thread_id=message_thread_id,
        )
    return len(chunk)


def _summary_text(lang: str, entries: list[GiveawayCatalogEntry]) -> str:
    names: list[str] = []
    for e in entries:
        label = e.name or _clean_title_for_search(e.title) or e.title
        names.append(f"• {html.escape(label)}")
    listing = "\n".join(names)
    return t("giveaways_new_summary", lang, list=listing)


async def _send_matching_list(
    bot: Any,
    chat_id: int,
    *,
    db: Database,
    application: Any,
    user_id: int,
    lang: str,
    mark_seen: bool,
    set_first_sent: bool = False,
) -> int:
    prefs = _prefs_or_empty(db, user_id)
    entries = await _entries_for_prefs(db, prefs, lang)
    if not entries:
        await bot.send_message(
            chat_id,
            t("giveaways_empty", lang),
            reply_markup=_menu(lang, user_id),
        )
        if set_first_sent:
            db.upsert_giveaways_prefs(
                user_id,
                stores=prefs.stores,
                platforms=prefs.platforms,
                digest_enabled=True,
                first_digest_sent=True,
                last_digest_at=int(time.time()),
            )
        return 0

    stored = _store_browse(application, user_id, entries, lang)
    await _send_cards_batch(
        bot, chat_id, db=db, entries=stored, lang=lang, offset=0
    )
    if mark_seen:
        now = int(time.time())
        for e in stored:
            db.mark_giveaway_seen(user_id, e.source, e.external_id, seen_at=now)
    if set_first_sent:
        db.upsert_giveaways_prefs(
            user_id,
            stores=prefs.stores,
            platforms=prefs.platforms,
            digest_enabled=True,
            first_digest_sent=True,
            last_digest_at=int(time.time()),
        )
    return len(stored)


async def open_giveaways_hub(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    user = update.effective_user
    if not user:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    if not giveaways_feature_available(db, user.id):
        text = t("giveaways_beta_required", lang)
        if query:
            await query.answer()
            await query.edit_message_text(text)
        else:
            await update.effective_message.reply_text(text)
        return ConversationHandler.END
    prefs = _prefs_or_empty(db, user.id)
    show_fresh = bool(
        prefs.stores and prefs.platforms and prefs.first_digest_sent
    )
    cut = prefs.deal_cut_min
    if cut is not None and 0 <= int(cut) <= 99:
        discount_line = t("giveaways_hub_discount", lang, cut=int(cut))
    else:
        discount_line = t("giveaways_hub_discount_off", lang)
    text = t(
        "giveaways_hub",
        lang,
        stores=len(prefs.stores),
        platforms=len(prefs.platforms),
        discount=discount_line,
        status=(
            t("giveaways_status_on", lang)
            if prefs.digest_enabled
            else t("giveaways_status_off", lang)
        ),
    )
    markup = giveaways_hub_keyboard(
        lang,
        digest_enabled=prefs.digest_enabled,
        show_fresh=show_fresh,
    )
    if query:
        await query.answer()
        try:
            await query.edit_message_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update),
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
    else:
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    return ConversationHandler.END


async def _maybe_activate_and_send_first(
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    user_id: int,
    lang: str,
    chat_id: int,
) -> None:
    prefs = _prefs_or_empty(db, user_id)
    if not prefs.stores or not prefs.platforms:
        return
    if prefs.digest_enabled and prefs.first_digest_sent:
        return
    db.upsert_giveaways_prefs(
        user_id,
        stores=prefs.stores,
        platforms=prefs.platforms,
        digest_enabled=True,
    )
    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(context.application.job_queue, db)
    async with request_progress(context.bot, chat_id, lang):
        await _send_matching_list(
            context.bot,
            chat_id,
            db=db,
            application=context.application,
            user_id=user_id,
            lang=lang,
            mark_seen=True,
            set_first_sent=True,
        )


def _discount_prompt_text(lang: str, prefs: Any) -> str:
    cut = prefs.deal_cut_min
    if cut is not None and 0 <= int(cut) <= 99:
        current = t("giveaways_discount_current", lang, cut=int(cut))
    else:
        current = t("giveaways_discount_current_off", lang)
    return t("giveaways_discount_prompt", lang, current=current)


async def start_giveaways_discount(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    await query.answer()
    if not giveaways_feature_available(db, user.id):
        await query.edit_message_text(t("giveaways_beta_required", lang))
        return ConversationHandler.END
    prefs = _prefs_or_empty(db, user.id)
    text = _discount_prompt_text(lang, prefs)
    try:
        await query.edit_message_text(
            text,
            reply_markup=_discount_keyboard(lang),
            parse_mode=ParseMode.HTML,
        )
    except BadRequest:
        await context.bot.send_message(
            reply_chat_id(update),
            text,
            reply_markup=_discount_keyboard(lang),
            parse_mode=ParseMode.HTML,
        )
    await _pulse_wizard_keyboard(
        context.bot, reply_chat_id(update), lang, back=False
    )
    return GIVEAWAYS_DISCOUNT


async def receive_giveaways_discount(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.text:
        return GIVEAWAYS_DISCOUNT
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    if not giveaways_feature_available(db, user.id):
        await msg.reply_text(t("giveaways_beta_required", lang))
        return ConversationHandler.END
    raw = (msg.text or "").strip().replace("%", "")
    try:
        value = int(raw)
    except ValueError:
        await msg.reply_text(t("giveaways_discount_invalid", lang))
        return GIVEAWAYS_DISCOUNT
    if value < 0 or value > 100:
        await msg.reply_text(t("giveaways_discount_invalid", lang))
        return GIVEAWAYS_DISCOUNT
    prefs = _prefs_or_empty(db, user.id)
    if value == 100:
        cut: int | None = None
        confirm = t("giveaways_discount_set_free", lang)
    else:
        cut = value
        confirm = t("giveaways_discount_set", lang, cut=value)
    db.upsert_giveaways_prefs(
        user.id,
        stores=prefs.stores,
        platforms=prefs.platforms,
        digest_enabled=prefs.digest_enabled,
        first_digest_sent=prefs.first_digest_sent,
        last_digest_at=prefs.last_digest_at,
        deal_cut_min=cut,
    )
    await msg.reply_text(confirm, reply_markup=_menu(lang, user.id))
    prefs = _prefs_or_empty(db, user.id)
    if prefs.deal_cut_min is not None and 0 <= int(prefs.deal_cut_min) <= 99:
        discount_line = t(
            "giveaways_hub_discount", lang, cut=int(prefs.deal_cut_min)
        )
    else:
        discount_line = t("giveaways_hub_discount_off", lang)
    show_fresh = bool(
        prefs.stores and prefs.platforms and prefs.first_digest_sent
    )
    hub = t(
        "giveaways_hub",
        lang,
        stores=len(prefs.stores),
        platforms=len(prefs.platforms),
        discount=discount_line,
        status=(
            t("giveaways_status_on", lang)
            if prefs.digest_enabled
            else t("giveaways_status_off", lang)
        ),
    )
    await msg.reply_text(
        hub,
        reply_markup=giveaways_hub_keyboard(
            lang,
            digest_enabled=prefs.digest_enabled,
            show_fresh=show_fresh,
        ),
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def on_giveaways_discount_clear(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user.id)
    await query.answer()
    prefs = _prefs_or_empty(db, user.id)
    db.upsert_giveaways_prefs(
        user.id,
        stores=prefs.stores,
        platforms=prefs.platforms,
        digest_enabled=prefs.digest_enabled,
        first_digest_sent=prefs.first_digest_sent,
        last_digest_at=prefs.last_digest_at,
        deal_cut_min=None,
    )
    await query.edit_message_text(t("giveaways_discount_set_free", lang))
    await open_giveaways_hub(update, context)
    return ConversationHandler.END


async def cancel_giveaways_discount(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user = update.effective_user
    if user:
        db: Database = context.application.bot_data["db"]
        lang = _user_lang(db, user.id)
        if update.callback_query:
            await update.callback_query.answer()
        await open_giveaways_hub(update, context)
        if update.effective_message and not update.callback_query:
            await update.effective_message.reply_text(
                "✓", reply_markup=_menu(lang, user.id)
            )
    return ConversationHandler.END


async def on_giveaways_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    user_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user_id)
    data = query.data
    chat_id = reply_chat_id(update)

    if not giveaways_feature_available(db, user_id) and data != "gv:close":
        await query.answer()
        await query.edit_message_text(t("giveaways_beta_required", lang))
        return

    if data == "gv:noop":
        await query.answer()
        return

    if data in ("gv:close",):
        await query.answer()
        try:
            await query.edit_message_text(t("giveaways_closed", lang))
        except BadRequest:
            pass
        await context.bot.send_message(
            chat_id, "✓", reply_markup=_menu(lang, user_id)
        )
        return

    if data == "gv:hub":
        await open_giveaways_hub(update, context)
        return

    if data == "gv:disable":
        await query.answer()
        prefs = _prefs_or_empty(db, user_id)
        db.upsert_giveaways_prefs(
            user_id,
            stores=prefs.stores,
            platforms=prefs.platforms,
            digest_enabled=False,
        )
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)
        await query.edit_message_text(t("giveaways_disabled", lang))
        await open_giveaways_hub(update, context)
        return

    if data == "gv:stores":
        await query.answer()
        prefs = _prefs_or_empty(db, user_id)
        selected = set(prefs.stores)
        await query.edit_message_text(
            t("giveaways_pick_stores", lang),
            reply_markup=_checkbox_list_keyboard(
                lang,
                kind="stores",
                ids=STORE_IDS,
                selected=selected,
                label_fn=_store_label,
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "gv:platforms":
        await query.answer()
        prefs = _prefs_or_empty(db, user_id)
        selected = set(prefs.platforms)
        await query.edit_message_text(
            t("giveaways_pick_platforms", lang),
            reply_markup=_checkbox_list_keyboard(
                lang,
                kind="platforms",
                ids=PLATFORM_IDS,
                selected=selected,
                label_fn=_platform_label,
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("gv:stores:") or data.startswith("gv:platforms:"):
        await query.answer()
        kind = "stores" if data.startswith("gv:stores:") else "platforms"
        action = data.split(":")[2]
        prefs = _prefs_or_empty(db, user_id)
        selected = set(prefs.stores if kind == "stores" else prefs.platforms)
        ids = STORE_IDS if kind == "stores" else PLATFORM_IDS
        label_fn = _store_label if kind == "stores" else _platform_label

        if action == "toggle":
            sid = data.split(":")[-1]
            if sid in selected:
                selected.discard(sid)
            else:
                selected.add(sid)
        elif action == "all":
            selected = set(ids)
        elif action == "done":
            stores = list(selected) if kind == "stores" else prefs.stores
            platforms = list(selected) if kind == "platforms" else prefs.platforms
            if kind == "stores":
                stores = [s for s in STORE_IDS if s in selected]
            else:
                platforms = [p for p in PLATFORM_IDS if p in selected]
            db.upsert_giveaways_prefs(
                user_id,
                stores=stores,
                platforms=platforms,
                digest_enabled=prefs.digest_enabled,
                first_digest_sent=prefs.first_digest_sent,
                last_digest_at=prefs.last_digest_at,
            )
            await open_giveaways_hub(update, context)
            await _maybe_activate_and_send_first(
                context, db, user_id, lang, chat_id
            )
            return

        if kind == "stores":
            db.upsert_giveaways_prefs(
                user_id,
                stores=[s for s in STORE_IDS if s in selected],
                platforms=prefs.platforms,
                digest_enabled=prefs.digest_enabled,
                first_digest_sent=prefs.first_digest_sent,
                last_digest_at=prefs.last_digest_at,
            )
        else:
            db.upsert_giveaways_prefs(
                user_id,
                stores=prefs.stores,
                platforms=[p for p in PLATFORM_IDS if p in selected],
                digest_enabled=prefs.digest_enabled,
                first_digest_sent=prefs.first_digest_sent,
                last_digest_at=prefs.last_digest_at,
            )
        prompt = (
            t("giveaways_pick_stores", lang)
            if kind == "stores"
            else t("giveaways_pick_platforms", lang)
        )
        await query.edit_message_reply_markup(
            reply_markup=_checkbox_list_keyboard(
                lang,
                kind=kind,
                ids=ids,
                selected=selected,
                label_fn=label_fn,
            )
        )
        # keep prompt text stable
        try:
            await query.edit_message_text(
                prompt,
                reply_markup=_checkbox_list_keyboard(
                    lang,
                    kind=kind,
                    ids=ids,
                    selected=selected,
                    label_fn=label_fn,
                ),
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            pass
        return

    if data == "gv:fresh" or data.startswith("gv:fresh:"):
        await query.answer()
        prefs = _prefs_or_empty(db, user_id)
        if not (prefs.stores and prefs.platforms and prefs.first_digest_sent):
            await query.edit_message_text(t("giveaways_fresh_locked", lang))
            return
        async with request_progress(context.bot, chat_id, lang):
            await _send_matching_list(
                context.bot,
                chat_id,
                db=db,
                application=context.application,
                user_id=user_id,
                lang=lang,
                mark_seen=False,
            )
        return

    if data == "gv:details":
        await query.answer()
        # Digest lives in giveaway_watch topic — keep progress + cards there.
        thread_id = _callback_alert_thread_id(query)
        loaded = _load_browse(context.application, user_id)
        if not loaded:
            # Cold path (restart): only the last digest batch — never the full
            # filtered catalog («Свежие раздачи» / gv:fresh is for that).
            entries = db.get_giveaways_last_digest(user_id)
            if entries:
                entries = _store_browse(
                    context.application, user_id, entries, lang
                )
            else:
                empty_kwargs: dict[str, Any] = {}
                if thread_id is not None:
                    empty_kwargs["message_thread_id"] = thread_id
                await context.bot.send_message(
                    chat_id, t("giveaways_empty", lang), **empty_kwargs
                )
                return
            browse_lang = lang
        else:
            entries, browse_lang = loaded
        async with request_progress(
            context.bot, chat_id, lang, message_thread_id=thread_id
        ):
            await _send_cards_batch(
                context.bot,
                chat_id,
                db=db,
                entries=entries,
                lang=browse_lang or lang,
                offset=0,
                message_thread_id=thread_id,
            )
        return

    if data.startswith("gv:more:"):
        await query.answer()
        thread_id = _callback_alert_thread_id(query)
        try:
            offset = int(data.split(":")[-1])
        except ValueError:
            offset = 0
        loaded = _load_browse(context.application, user_id)
        if not loaded:
            empty_kwargs = {}
            if thread_id is not None:
                empty_kwargs["message_thread_id"] = thread_id
            await context.bot.send_message(
                chat_id, t("giveaways_empty", lang), **empty_kwargs
            )
            return
        entries, browse_lang = loaded
        async with request_progress(
            context.bot, chat_id, lang, message_thread_id=thread_id
        ):
            await _send_cards_batch(
                context.bot,
                chat_id,
                db=db,
                entries=entries,
                lang=browse_lang or lang,
                offset=offset,
                message_thread_id=thread_id,
            )
        return

    if data.startswith("gv:streams:"):
        await on_giveaways_find_streams(update, context)
        return

    await query.answer()


async def on_giveaways_find_streams(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()
    user_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, user_id)
    try:
        game_id = int(query.data.split(":")[-1])
    except (TypeError, ValueError):
        return
    game = db.igdb_game_by_id(game_id) or {}
    game_name = str(game.get("name") or "").strip() or f"#{game_id}"
    twitch = context.application.bot_data.get("twitch")
    cat_id = ""
    cat_name = game_name
    if twitch is not None:
        try:
            cat = await asyncio.to_thread(
                twitch.resolve_twitch_category_for_igdb_game,
                game_id,
                game_name=game_name,
            )
        except Exception:
            logger.exception(
                "giveaways find-streams category resolve failed game=%s", game_id
            )
            cat = None
        if cat:
            cat_id = str(cat.get("id") or "").strip()
            cat_name = str(cat.get("name") or game_name).strip() or game_name
    if not cat_id:
        await context.bot.send_message(
            reply_chat_id(update),
            t("giveaways_find_streams_none", lang, game=html.escape(game_name)),
            parse_mode=ParseMode.HTML,
            reply_markup=_menu(lang, user_id),
        )
        return
    from db.models import WatchPrefs
    from handlers.watch import _send_watch_suggestions

    prefs = WatchPrefs(
        categories=[{"id": cat_id, "name": cat_name}],
        min_viewers=0,
        max_viewers=None,
        language=None,
        tags=[],
        exclude_mature=True,
    )
    await _send_watch_suggestions(
        bot=context.bot,
        chat_id=reply_chat_id(update),
        user_id=user_id,
        context=context,
        prefs=prefs,
    )


async def check_giveaways_digest(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    bot = context.bot
    # Daily enriched snapshot (HTTP + IGDB) — browse/digest/watch read from DB.
    catalog = await ensure_giveaways_catalog(db, force=True)
    owner_ids = db.list_giveaways_digest_owner_ids()
    now = int(time.time())
    for owner_id in owner_ids:
        if not giveaways_feature_available(db, owner_id):
            continue
        prefs = _prefs_or_empty(db, owner_id)
        if not prefs.stores or not prefs.platforms or not prefs.digest_enabled:
            continue
        if not giveaways_digest_due(prefs.last_digest_at):
            continue
        lang = _user_lang(db, owner_id)
        matched = await _entries_for_prefs(
            db, prefs, lang, catalog=catalog
        )
        new_entries = [
            e
            for e in matched
            if not db.has_seen_giveaway(owner_id, e.source, e.external_id)
        ]
        if not new_entries:
            db.upsert_giveaways_prefs(
                owner_id,
                stores=prefs.stores,
                platforms=prefs.platforms,
                digest_enabled=True,
                first_digest_sent=prefs.first_digest_sent or True,
                last_digest_at=now,
            )
            continue
        try:
            stored = _store_browse(
                context.application, owner_id, new_entries, lang
            )
            db.set_giveaways_last_digest(owner_id, stored)
            from dm_topics import resolve_user_topic_thread

            thread_id = await resolve_user_topic_thread(
                bot, db, owner_id, "giveaway_watch", lang=lang
            )
            send_kwargs: dict[str, Any] = {
                "parse_mode": ParseMode.HTML,
                "reply_markup": _details_keyboard(lang),
                "disable_web_page_preview": True,
            }
            if thread_id:
                send_kwargs["message_thread_id"] = thread_id
            await bot.send_message(
                owner_id,
                _summary_text(lang, stored),
                **send_kwargs,
            )
            for e in stored:
                db.mark_giveaway_seen(owner_id, e.source, e.external_id, seen_at=now)
            db.upsert_giveaways_prefs(
                owner_id,
                stores=prefs.stores,
                platforms=prefs.platforms,
                digest_enabled=True,
                first_digest_sent=True,
                last_digest_at=now,
            )
        except Forbidden:
            logger.info("giveaways digest forbidden owner=%s", owner_id)
        except Exception:
            logger.exception("giveaways digest failed owner=%s", owner_id)
    from handlers.giveaway_watch import check_giveaway_watch_alerts

    await check_giveaway_watch_alerts(context)
