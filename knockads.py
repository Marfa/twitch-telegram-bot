"""KnockAds in-bot ads for free users (DM only).

Placement (at most once per UTC day per user):
- right after a successful live stream alert in a private DM, or
- a once-daily standalone DM if no ad was sent yet that day.

Each unique creative is shown to ADMIN_USER_IDS first. Users receive it only
after an admin approves that creative.

Security invariants (bot secrets must never reach KnockAds):
- Request body is an allowlisted dict: block_id, tg_user_id, lang, chat_type.
- Authorization uses only KNOCKADS_API_KEY — never TELEGRAM_BOT_TOKEN or other env.
- Ads are delivered via python-telegram-bot (token stays inside PTB).
- Response send_params / URLs are allowlisted before any Telegram send.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config import KNOCKADS_API_KEY, KNOCKADS_BLOCK_ID, KNOCKADS_ENABLED

logger = logging.getLogger(__name__)

AD_ENDPOINT = "https://app.knockads.com/adn/v1/bot/ad"
_REQUEST_TIMEOUT_S = 3.0
_USER_AGENT = "twitch-telegram-bot"
_DAILY_BATCH = 150
_DAILY_INTERACTION_DAYS = 30
_SEND_PAUSE_S = 0.05

_REQUEST_BODY_KEYS = frozenset({"block_id", "tg_user_id", "lang", "chat_type"})
_CREATIVE_ID_KEYS = ("creative_id", "campaign_id", "ad_id")
_SEND_PARAM_KEYS = frozenset(
    {
        "parse_mode",
        "protect_content",
        "disable_web_page_preview",
        "disable_notification",
        "allow_paid_broadcast",
        "message_effect_id",
    }
)

_SESSION = requests.Session()


def api_configured() -> bool:
    return bool(KNOCKADS_ENABLED and KNOCKADS_API_KEY and KNOCKADS_BLOCK_ID)


def utc_day_start(ts: int | None = None) -> int:
    """Unix timestamp of 00:00 UTC for the given instant."""
    when = int(ts if ts is not None else time.time())
    dt = datetime.fromtimestamp(when, tz=timezone.utc)
    start = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
    return int(start.timestamp())


def build_ad_request_body(
    *,
    tg_user_id: int,
    chat_type: str = "private",
    lang: str | None = None,
    block_id: str | None = None,
) -> dict[str, Any]:
    """Build the KnockAds request body — allowlisted keys only."""
    body: dict[str, Any] = {
        "block_id": (block_id or KNOCKADS_BLOCK_ID or "").strip(),
        "tg_user_id": int(tg_user_id),
        "chat_type": str(chat_type),
    }
    if lang:
        body["lang"] = str(lang)
    unexpected = set(body) - _REQUEST_BODY_KEYS
    if unexpected:
        raise ValueError(f"KnockAds body has unexpected keys: {sorted(unexpected)}")
    return body


def _auth_headers() -> dict[str, str]:
    if not KNOCKADS_API_KEY:
        raise RuntimeError("KNOCKADS_API_KEY is not set")
    return {
        "Authorization": f"Bearer {KNOCKADS_API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
    }


def _safe_https_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return url


def _sanitize_send_params(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): value
        for key, value in raw.items()
        if key in _SEND_PARAM_KEYS
    }


def fetch_ad(
    *,
    tg_user_id: int,
    chat_type: str = "private",
    lang: str | None = None,
) -> dict[str, Any] | None:
    """POST /adn/v1/bot/ad. Returns ad dict, empty dict on no_fill, None on error."""
    if not api_configured():
        return None
    body = build_ad_request_body(
        tg_user_id=tg_user_id, chat_type=chat_type, lang=lang
    )
    try:
        resp = _SESSION.post(
            AD_ENDPOINT,
            json=body,
            headers=_auth_headers(),
            timeout=_REQUEST_TIMEOUT_S,
        )
    except requests.RequestException as exc:
        logger.debug("KnockAds request failed: %s", type(exc).__name__)
        return None
    if resp.status_code >= 400:
        logger.debug("KnockAds HTTP %s", resp.status_code)
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("no_fill"):
        return {}
    return data


def _eligible_free_user(db, user_id: int) -> bool:
    """Free users only — full plan / trial / à la carte Premium skip ads."""
    import premium as prem

    if db.is_bot_blocked(user_id):
        return False
    if prem.is_premium(db, user_id):
        return False
    last = db.get_knockads_last_ad_at(user_id)
    if last and int(last) >= utc_day_start():
        return False
    return True


def _creative_destination_key(ad: dict[str, Any]) -> str:
    """Normalized click destination ``scheme://host/path`` — query/fragment
    (per-request tracking params) ignored so one creative keeps one fingerprint."""
    url = _safe_https_url(ad.get("click_url"))
    if not url:
        return ""
    try:
        parts = urlparse(url)
    except Exception:
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    return f"{parts.scheme}://{host}{parts.path or '/'}"[:200]


def creative_fingerprint(ad: dict[str, Any]) -> str:
    """Stable id for one unique KnockAds creative.

    The click destination is part of the identity: an approved creative whose
    ``click_url`` later changes must go back through admin review instead of
    silently delivering the new destination to users.
    """
    dest = _creative_destination_key(ad)
    dest_hash = (
        hashlib.sha256(dest.encode("utf-8")).hexdigest()[:16] if dest else ""
    )
    for key in _CREATIVE_ID_KEYS:
        raw = ad.get(key)
        if isinstance(raw, (str, int)) and str(raw).strip():
            return f"{key}:{str(raw).strip()}:{dest_hash}"[:180]
    blob = "\n".join(
        (
            str(ad.get("text_html") or "").strip(),
            str(ad.get("image_url") or "").strip(),
            str(ad.get("button_text") or "").strip(),
            dest,
        )
    )
    return "h:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _creative_payload(ad: dict[str, Any]) -> str:
    return json.dumps(
        {
            "text_html": ad.get("text_html"),
            "image_url": ad.get("image_url"),
            "button_text": ad.get("button_text"),
            "click_url": ad.get("click_url"),
            "send_params": ad.get("send_params")
            if isinstance(ad.get("send_params"), dict)
            else {},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _ad_markup(ad: dict[str, Any], *, lang: str) -> InlineKeyboardMarkup | None:
    from i18n import dm_main_menu_button

    button_text = ad.get("button_text")
    click_url = _safe_https_url(ad.get("click_url"))
    if not isinstance(button_text, str) or not button_text.strip() or not click_url:
        return None
    rows = [
        [InlineKeyboardButton(button_text.strip()[:64], url=click_url)],
        [dm_main_menu_button(lang)],
    ]
    return InlineKeyboardMarkup(rows)


def _review_markup(
    ad: dict[str, Any], *, lang: str, creative_id: int
) -> InlineKeyboardMarkup | None:
    from i18n import dm_main_menu_button, t

    base = _ad_markup(ad, lang=lang)
    if base is None:
        return None
    rows = [list(row) for row in base.inline_keyboard[:-1]]
    rows.append(
        [
            InlineKeyboardButton(
                t("knockads_approve", lang), callback_data=f"ka:ok:{int(creative_id)}"
            ),
            InlineKeyboardButton(
                t("knockads_reject", lang), callback_data=f"ka:no:{int(creative_id)}"
            ),
        ]
    )
    rows.append([dm_main_menu_button(lang)])
    return InlineKeyboardMarkup(rows)


async def _send_ad_creative(
    bot,
    *,
    chat_id: int,
    ad: dict[str, Any],
    lang: str,
    markup: InlineKeyboardMarkup | None = None,
) -> bool:
    text = ad.get("text_html")
    if not isinstance(text, str) or not text.strip():
        return False
    markup = markup if markup is not None else _ad_markup(ad, lang=lang)
    if markup is None:
        return False
    send_params = _sanitize_send_params(ad.get("send_params"))
    if "parse_mode" not in send_params:
        send_params["parse_mode"] = "HTML"
    image_url = _safe_https_url(ad.get("image_url"))
    from message_fx import message_fx_disabled

    try:
        with message_fx_disabled():
            if image_url:
                photo_params = {
                    k: v
                    for k, v in send_params.items()
                    if k not in ("disable_web_page_preview", "link_preview_options")
                }
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=image_url,
                    caption=text,
                    reply_markup=markup,
                    **photo_params,
                )
            else:
                await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=markup,
                    **send_params,
                )
        return True
    except Exception:
        logger.debug("KnockAds send failed chat_id=%s", chat_id, exc_info=True)
        return False


def resolve_ad_lang(
    db,
    user_id: int,
    *,
    language_code: str | None = None,
) -> str:
    """Locale for KnockAds + menu button: bot setting first, then Telegram hint.

    Always returns a supported bot locale (en/ru/uk/it/es) so creatives match the
    language the user already uses in the bot UI.
    """
    from i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES

    candidates: list[str] = []
    try:
        stored = db.get_user_locale(int(user_id))
    except Exception:
        stored = None
    if stored:
        candidates.append(str(stored))
    if language_code:
        candidates.append(str(language_code))

    for raw in candidates:
        code = raw.strip().lower().replace("_", "-")
        if not code:
            continue
        primary = code.split("-", 1)[0]
        if primary in SUPPORTED_LOCALES:
            return primary
        if code in SUPPORTED_LOCALES:
            return code
    return DEFAULT_LOCALE


async def maybe_send_ad(
    bot,
    db,
    user_id: int,
    *,
    reason: str,
    language_code: str | None = None,
) -> bool:
    """Fetch + send one ad for a free user if due today. Never raises."""
    if not api_configured():
        return False
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    if uid <= 0 or not _eligible_free_user(db, uid):
        return False

    lang = resolve_ad_lang(db, uid, language_code=language_code)

    try:
        ad = await asyncio.to_thread(
            fetch_ad, tg_user_id=uid, chat_type="private", lang=lang
        )
    except Exception:
        logger.debug("KnockAds fetch crashed", exc_info=True)
        return False
    if not ad:
        return False

    fingerprint = creative_fingerprint(ad)
    try:
        creative = db.ensure_knockads_creative(fingerprint, _creative_payload(ad))
    except Exception:
        logger.debug("KnockAds creative store failed", exc_info=True)
        return False
    status = str(creative.get("status") or "")
    if status == "rejected":
        return False
    if status != "approved":
        if int(creative.get("notified_at") or 0) <= 0:
            await _notify_admins_creative(
                bot, db, creative_id=int(creative["id"]), ad=ad
            )
        return False

    ok = await _send_ad_creative(bot, chat_id=uid, ad=ad, lang=lang)
    if ok:
        try:
            db.mark_knockads_ad_sent(uid)
        except Exception:
            logger.debug("KnockAds mark sent failed user=%s", uid, exc_info=True)
        logger.info("KnockAds ad sent user=%s reason=%s", uid, reason)
    return ok


async def maybe_offer_after_live_alert(bot, db, user_id: int) -> bool:
    """Call after a successful live alert delivered to a private DM."""
    return await maybe_send_ad(bot, db, user_id, reason="live_alert")


async def _notify_admins_creative(
    bot, db, *, creative_id: int, ad: dict[str, Any]
) -> None:
    from config import ADMIN_USER_IDS
    from i18n import DEFAULT_LOCALE, t

    sent_any = False
    for admin_id in ADMIN_USER_IDS:
        try:
            lang = db.get_user_locale(int(admin_id)) or DEFAULT_LOCALE
        except Exception:
            lang = DEFAULT_LOCALE
        markup = _review_markup(ad, lang=lang, creative_id=creative_id)
        if markup is None:
            continue
        try:
            await bot.send_message(
                chat_id=int(admin_id),
                text=t("knockads_review_intro", lang),
                disable_web_page_preview=True,
            )
            ok = await _send_ad_creative(
                bot,
                chat_id=int(admin_id),
                ad=ad,
                lang=lang,
                markup=markup,
            )
            sent_any = sent_any or ok
        except Exception:
            logger.debug(
                "KnockAds admin preview failed admin=%s", admin_id, exc_info=True
            )
    if sent_any:
        try:
            db.mark_knockads_creative_notified(int(creative_id))
        except Exception:
            logger.debug("KnockAds mark notified failed", exc_info=True)


async def on_knockads_review(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Admin approve/reject for one unique KnockAds creative."""
    from bot_helpers import _can_use_admin_tools, _user_lang
    from i18n import dm_main_menu_keyboard, t

    query = update.callback_query
    if query is None or query.from_user is None or not query.data:
        return
    user_id = int(query.from_user.id)
    lang = _user_lang(context, user_id)
    if not _can_use_admin_tools(user_id):
        await query.answer()
        return
    parts = str(query.data).split(":")
    if len(parts) != 3 or parts[0] != "ka" or parts[1] not in ("ok", "no"):
        await query.answer()
        return
    try:
        creative_id = int(parts[2])
    except ValueError:
        await query.answer()
        return
    db = context.application.bot_data.get("db")
    if db is None:
        await query.answer()
        return
    wanted = "approved" if parts[1] == "ok" else "rejected"
    status = db.decide_knockads_creative(creative_id, wanted, user_id)
    if status is None:
        await query.answer(t("knockads_review_missing", lang), show_alert=True)
        return
    if status == wanted:
        key = (
            "knockads_review_approved"
            if status == "approved"
            else "knockads_review_rejected"
        )
    else:
        key = "knockads_review_already"
    await query.answer(t(key, lang))
    try:
        await query.edit_message_reply_markup(
            reply_markup=dm_main_menu_keyboard(lang)
        )
    except Exception:
        logger.debug("KnockAds review markup edit failed", exc_info=True)


async def run_daily_knockads(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Once-daily DM ads for free users who did not get an alert-adjacent ad today."""
    if not api_configured():
        return
    db = context.application.bot_data.get("db")
    bot = context.bot
    if db is None:
        return
    day_start = utc_day_start()
    interaction_floor = int(time.time()) - _DAILY_INTERACTION_DAYS * 86400
    try:
        candidates = db.list_knockads_daily_candidates(
            day_start_unix=day_start,
            min_interaction_unix=interaction_floor,
            limit=_DAILY_BATCH,
        )
    except Exception:
        logger.exception("KnockAds daily candidate query failed")
        return

    sent = 0
    for uid in candidates:
        try:
            if await maybe_send_ad(bot, db, int(uid), reason="daily"):
                sent += 1
        except Exception:
            logger.debug("KnockAds daily send failed user=%s", uid, exc_info=True)
        await asyncio.sleep(_SEND_PAUSE_S)
    if candidates:
        logger.info(
            "KnockAds daily pass candidates=%s sent=%s", len(candidates), sent
        )
