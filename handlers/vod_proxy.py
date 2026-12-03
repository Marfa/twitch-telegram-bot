"""Proxy VOD (Premium ``vod_proxy``): paste a VOD link → 24h player page."""
from __future__ import annotations

import asyncio
import html
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes, ConversationHandler

import premium as prem
import vod_proxy
from bot_helpers import _menu, _pulse_reply_keyboard, reply_chat_id
from db import Database
from i18n import DEFAULT_LOCALE, btn, t
from request_progress import request_progress

logger = logging.getLogger(__name__)

FEATURE_ID = vod_proxy.FEATURE_ID


def _user_lang(db: Database, user_id: int) -> str:
    return db.get_user_locale(user_id) or DEFAULT_LOCALE


def _wz() -> dict[str, int]:
    from bot import VOD_PROXY_LINK

    return {"VOD_PROXY_LINK": VOD_PROXY_LINK}


def _active_links_section(db: Database, user_id: int, lang: str) -> str:
    """«Сгенерированные ссылки» block for the prompt; empty when none active."""
    try:
        from config import PUBLIC_BASE_URL

        if not PUBLIC_BASE_URL:
            return ""
        links = db.list_active_vod_proxy_links(user_id, now=int(time.time()))
    except Exception:
        logger.exception("vod proxy list links failed user=%s", user_id)
        return ""
    if not links:
        return ""
    lines = [f"<b>{html.escape(t('vod_proxy_links_heading', lang))}</b>"]
    for link in links:
        url = f"{PUBLIC_BASE_URL}/vod/p/{link.token}"
        name = html.escape(link.title or link.vod_id)
        lines.append(
            f'{name} - <a href="{html.escape(url, quote=True)}">'
            f"{html.escape(t('vod_proxy_watch', lang))}</a>"
        )
    return "\n\n" + "\n".join(lines)


def _cancel_markup(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="vod_proxy:cancel"
                )
            ]
        ]
    )


async def start_vod_proxy(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    lang = _user_lang(db, user_id)
    chat_id = reply_chat_id(update)
    context.user_data.clear()
    if not await prem.has_feature(context.bot, db, user_id, FEATURE_ID):
        from premium_handlers import send_premium_screen

        await send_premium_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="vod_proxy",
            feature=FEATURE_ID,
        )
        return ConversationHandler.END
    await context.bot.send_message(
        chat_id,
        t("vod_proxy_prompt", lang) + _active_links_section(db, user_id, lang),
        reply_markup=_cancel_markup(lang),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return _wz()["VOD_PROXY_LINK"]


async def receive_vod_proxy_link(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    lang = _user_lang(db, user_id)
    chat_id = reply_chat_id(update)
    text = (update.effective_message.text or "").strip()
    vod_id = vod_proxy.parse_vod_id(text)
    if vod_id is None:
        await update.effective_message.reply_text(
            t("vod_proxy_invalid", lang),
            reply_markup=_cancel_markup(lang),
            disable_web_page_preview=True,
        )
        return _wz()["VOD_PROXY_LINK"]
    if not await prem.has_feature(context.bot, db, user_id, FEATURE_ID):
        from premium_handlers import send_premium_screen

        await send_premium_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="vod_proxy",
            feature=FEATURE_ID,
        )
        return ConversationHandler.END
    try:
        async with request_progress(context.bot, chat_id, lang):
            info = await asyncio.to_thread(vod_proxy.validate_vod, vod_id)
    except vod_proxy.VodUnavailable as exc:
        key = {
            "not_found": "vod_proxy_not_found",
            "forbidden": "vod_proxy_forbidden",
        }.get(exc.reason, "vod_proxy_failed")
        await update.effective_message.reply_text(
            t(key, lang),
            reply_markup=_cancel_markup(lang),
            disable_web_page_preview=True,
        )
        return _wz()["VOD_PROXY_LINK"]
    except Exception:
        logger.exception("vod proxy validate failed vod=%s", vod_id)
        await update.effective_message.reply_text(
            t("vod_proxy_failed", lang),
            reply_markup=_cancel_markup(lang),
            disable_web_page_preview=True,
        )
        return _wz()["VOD_PROXY_LINK"]
    from config import PUBLIC_BASE_URL

    if not PUBLIC_BASE_URL:
        await update.effective_message.reply_text(
            t("vod_proxy_failed", lang),
            reply_markup=_cancel_markup(lang),
            disable_web_page_preview=True,
        )
        return _wz()["VOD_PROXY_LINK"]
    token = vod_proxy.create_page_token(vod_id, user_id, lang=lang)
    url = f"{PUBLIC_BASE_URL}/vod/p/{token}"
    try:
        _now = int(time.time())
        db.add_vod_proxy_link(
            user_id=user_id,
            vod_id=vod_id,
            title=str(
                info.get("title")
                or info.get("display_name")
                or info.get("login")
                or vod_id
            ),
            token=token,
            created_at=_now,
            expires_at=_now + vod_proxy.PAGE_TTL_SEC,
        )
    except Exception:
        logger.exception("vod proxy save link failed vod=%s", vod_id)
    import analytics

    analytics.capture(user_id, "vod_proxy_link_created", {"vod_id": vod_id})
    await update.effective_message.reply_text(
        t(
            "vod_proxy_ready",
            lang,
            title=html.escape(str(info.get("title") or "")),
            channel=html.escape(
                str(info.get("display_name") or info.get("login") or "")
            ),
            duration=vod_proxy.format_duration(int(info.get("duration_sec") or 0)),
            url=html.escape(url, quote=True),
        ),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(t("vod_proxy_watch", lang), url=url)]]
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    await _pulse_reply_keyboard(context.bot, chat_id, _menu(lang, user_id))
    context.user_data.clear()
    return ConversationHandler.END


async def cancel_vod_proxy_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    db: Database = context.application.bot_data["db"]
    user_id = query.from_user.id
    lang = _user_lang(db, user_id)
    chat_id = reply_chat_id(update)
    try:
        await query.edit_message_text(t("cancelled", lang))
    except BadRequest:
        pass
    context.user_data.clear()
    await context.bot.send_message(
        chat_id, t("menu_main", lang), reply_markup=_menu(lang, user_id)
    )
    return ConversationHandler.END
