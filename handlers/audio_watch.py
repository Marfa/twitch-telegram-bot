"""Other → Audio watch setup (beta)."""
from __future__ import annotations

import html
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

import beta as beta_features
from audio_watch import (
    BETA_ID,
    agent_download_url,
    agent_online,
    ensure_pair_token,
    hook_url,
)
from bot_helpers import _menu, _user_lang, reply_chat_id, with_oauth_legal
from db import Database
from i18n import DEFAULT_LOCALE, t

logger = logging.getLogger(__name__)


def _setup_keyboard(lang: str, *, enabled: bool, dest: str, need_chat: bool) -> InlineKeyboardMarkup:
    on_off = t(
        "audio_watch_disable" if enabled else "audio_watch_enable",
        lang,
    )
    dest_label = t(
        "audio_watch_dest_chat" if dest == "telegram" else "audio_watch_dest_telegram",
        lang,
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(on_off, callback_data="audio_watch:toggle")],
        [InlineKeyboardButton(dest_label, callback_data="audio_watch:dest")],
        [
            InlineKeyboardButton(
                t("audio_watch_download_agent", lang),
                url=agent_download_url(),
            )
        ],
        [
            InlineKeyboardButton(
                t("audio_watch_new_code", lang), callback_data="audio_watch:rotate"
            )
        ],
    ]
    if need_chat:
        rows.append(
            [
                InlineKeyboardButton(
                    t("audio_watch_link_chat", lang),
                    callback_data="audio_watch:chat_oauth",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("audio_watch_back", lang), callback_data="audio_watch:back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def render_setup_text(db: Database, user_id: int, lang: str) -> str:
    watch = db.ensure_audio_watch(user_id)
    token = ensure_pair_token(db, user_id)
    watch = db.get_audio_watch(user_id) or watch
    dest = watch.dest if watch.dest in ("telegram", "chat") else "telegram"
    dest_name = t(
        "audio_watch_dest_telegram_name"
        if dest == "telegram"
        else "audio_watch_dest_chat_name",
        lang,
    )
    now = int(time.time())
    if agent_online(watch, now=now):
        raw_state = watch.agent_status or "listening"
        state_key = f"audio_watch_state_{raw_state}"
        state_label = t(state_key, lang)
        if state_label == state_key:
            state_label = raw_state
        status = t(
            "audio_watch_status_online",
            lang,
            state=state_label,
        )
    elif watch.last_seen_at:
        status = t("audio_watch_status_stale", lang)
    else:
        status = t("audio_watch_status_never", lang)
    enabled = t(
        "audio_watch_on" if watch.enabled else "audio_watch_off",
        lang,
    )
    url = hook_url() or "https://twitchbot.games/hooks/audio-watch"
    chat_note = ""
    if dest == "chat":
        auth = db.get_chat_auth(user_id)
        if not auth or not auth.refresh_token:
            chat_note = "\n\n" + t("audio_watch_need_chat", lang)
    problem = ""
    if watch.last_problem:
        prob_key = f"audio_watch_problem_{watch.last_problem}"
        prob_label = t(prob_key, lang)
        if prob_label == prob_key:
            prob_label = watch.last_problem
        problem = "\n" + t(
            "audio_watch_last_problem",
            lang,
            problem=prob_label,
        )
    return t(
        "audio_watch_setup",
        lang,
        enabled=enabled,
        dest=dest_name,
        status=status,
        code=html.escape(token),
        hook=html.escape(url),
        chat_note=chat_note,
        problem=problem,
    )


async def open_audio_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not beta_features.is_enabled(db, user_id, BETA_ID):
        await context.bot.send_message(
            reply_chat_id(update),
            t("audio_watch_beta_required", lang),
            reply_markup=_menu(lang, user_id),
        )
        return
    watch = db.ensure_audio_watch(user_id)
    ensure_pair_token(db, user_id)
    watch = db.get_audio_watch(user_id) or watch
    dest = watch.dest if watch.dest in ("telegram", "chat") else "telegram"
    auth = db.get_chat_auth(user_id)
    need_chat = dest == "chat" and (not auth or not auth.refresh_token)
    text = render_setup_text(db, user_id, lang)
    await context.bot.send_message(
        reply_chat_id(update),
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=_setup_keyboard(
            lang, enabled=bool(watch.enabled), dest=dest, need_chat=need_chat
        ),
        disable_web_page_preview=True,
    )


async def on_audio_watch_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    action = (query.data or "").split(":", 1)[-1]
    if not beta_features.is_enabled(db, user_id, BETA_ID):
        try:
            await query.edit_message_text(t("audio_watch_beta_required", lang))
        except Exception:
            pass
        return
    if action == "back":
        from i18n import other_menu_inline

        try:
            await query.edit_message_text("✓")
        except Exception:
            pass
        await context.bot.send_message(
            reply_chat_id(update),
            t("menu_other", lang),
            reply_markup=other_menu_inline(lang, user_id=user_id, db=db),
        )
        return
    if action == "toggle":
        watch = db.ensure_audio_watch(user_id)
        db.set_audio_watch_enabled(user_id, not watch.enabled)
    elif action == "dest":
        watch = db.ensure_audio_watch(user_id)
        nxt = "chat" if watch.dest != "chat" else "telegram"
        db.set_audio_watch_dest(user_id, nxt)
    elif action == "rotate":
        ensure_pair_token(db, user_id, rotate=True)
    elif action == "chat_oauth":
        await _start_chat_oauth(update, context, user_id, lang)
        return
    watch = db.get_audio_watch(user_id) or db.ensure_audio_watch(user_id)
    dest = watch.dest if watch.dest in ("telegram", "chat") else "telegram"
    auth = db.get_chat_auth(user_id)
    need_chat = dest == "chat" and (not auth or not auth.refresh_token)
    text = render_setup_text(db, user_id, lang)
    try:
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=_setup_keyboard(
                lang, enabled=bool(watch.enabled), dest=dest, need_chat=need_chat
            ),
            disable_web_page_preview=True,
        )
    except Exception:
        await context.bot.send_message(
            user_id,
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=_setup_keyboard(
                lang, enabled=bool(watch.enabled), dest=dest, need_chat=need_chat
            ),
            disable_web_page_preview=True,
        )


async def _start_chat_oauth(
    update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, lang: str
) -> None:
    from config import twitch_oauth_redirect_uri
    from health import create_pending_login_state

    twitch = context.application.bot_data.get("twitch")
    redirect = twitch_oauth_redirect_uri()
    if twitch is None or not redirect:
        await context.bot.send_message(
            user_id,
            t("audio_watch_oauth_unavailable", lang),
            reply_markup=_menu(lang, user_id),
        )
        return
    state = create_pending_login_state(user_id, lang, purpose="chat")
    url = twitch.build_authorize_url(
        redirect_uri=redirect, state=state, force_verify=True
    )
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    await context.bot.send_message(
        user_id,
        with_oauth_legal(t("audio_watch_oauth_prompt", lang), lang),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("audio_watch_oauth_button", lang), url=url
                    )
                ],
                [
                    InlineKeyboardButton(
                        t("audio_watch_back", lang),
                        callback_data="audio_watch:back",
                    )
                ],
            ]
        ),
        disable_web_page_preview=True,
    )


async def notify_audio_watch_chat_auth(application, owner_id: int) -> None:
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    from i18n import dm_main_menu_keyboard

    try:
        await application.bot.send_message(
            owner_id,
            t("audio_watch_need_chat", lang),
            reply_markup=dm_main_menu_keyboard(lang),
        )
    except Exception as exc:
        logger.warning(
            "audio_watch chat-auth DM failed owner=%s: %s",
            owner_id,
            type(exc).__name__,
        )
