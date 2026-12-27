from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    MenuButtonCommands,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from telegram.ext import Application, ContextTypes, ConversationHandler

import analytics
import beta as beta_features
import demo_mode
import premium as prem
from bot_helpers import (
    _menu,
    _pulse_reply_keyboard,
    _settings_inline,
    _user_lang,
    _user_notifications_paused,
    is_private_chat,
    reply_chat_id,
    with_oauth_legal,
)
from db import Database
from i18n import (
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    all_wizard_nav_buttons,
    beta_mode_keyboard,
    dm_main_menu_keyboard,
    ignore_igdb_delete_keyboard,
    ignore_igdb_pick_keyboard,
    ignore_keywords_keyboard,
    ignored_words_keyboard,
    is_menu_button,
    language_keyboard,
    other_menu_inline,
    sys_notifications_keyboard,
    t,
    whisper_alerts_keyboard,
)
from twitch import (
    IGNORE_IGDB_BETA_ID,
    IGNORE_IGDB_MAX,
    TwitchClient,
    merge_ignore_keywords,
    normalize_ignore_keywords,
    parse_ignore_igdb_entries,
)

logger = logging.getLogger(__name__)


def _log_whisper_oauth_missing_fields() -> None:
    logger.warning("Whisper OAuth missing token fields")


def _log_whisper_eventsub_failed(exc_type: str) -> None:
    logger.warning("Whisper EventSub subscribe failed (%s)", exc_type)


def _log_whisper_eventsub_delete_failed(exc_type: str) -> None:
    logger.warning("Delete whisper EventSub failed: %s", exc_type)


def _log_whisper_enable_failed(exc_type: str) -> None:
    logger.warning("Enable whisper alerts failed: %s", exc_type)


def _lang_select_state() -> int:
    from bot import LANG_SELECT

    return LANG_SELECT

def _global_ignore_state() -> int:
    from bot import GLOBAL_IGNORE_KEYWORDS

    return GLOBAL_IGNORE_KEYWORDS


def _global_ignore_igdb_state() -> int:
    from bot import GLOBAL_IGNORE_IGDB

    return GLOBAL_IGNORE_IGDB


def _global_ignore_igdb_del_state() -> int:
    from bot import GLOBAL_IGNORE_IGDB_DELETE

    return GLOBAL_IGNORE_IGDB_DELETE


def _igdb_kb_flags(db: Database, user_id: int) -> tuple[bool, bool]:
    show = beta_features.is_enabled(db, user_id, IGNORE_IGDB_BETA_ID)
    has = bool(db.get_global_ignore_igdb(user_id)) if show else False
    return show, has


def _ignore_igdb_label(entry: dict, lang: str) -> str:
    kind = str(entry.get("kind") or "")
    kind_label = t(f"ignore_igdb_kind_{kind}", lang)
    name = str(entry.get("name") or "?")
    return f"{kind_label}: {name}"


async def _resume_wizard_ignore_keywords(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    db: Database,
) -> int:
    from bot import IGNORE_KEYWORDS

    show_igdb, has_igdb = _igdb_kb_flags(db, user_id)
    as_cancel = bool(context.user_data.get("ignore_keywords_as_cancel"))
    markup = ignore_keywords_keyboard(
        lang,
        as_cancel=as_cancel,
        use_global=bool(context.user_data.get("use_global_ignore")),
        show_back=not as_cancel,
        show_cancel=not as_cancel,
        show_igdb=show_igdb,
        has_igdb=has_igdb,
    )
    await context.bot.send_message(
        user_id,
        t("ignore_keywords_prompt", lang),
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )
    return IGNORE_KEYWORDS


async def _resume_edit_ignore_keywords(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    db: Database,
) -> int:
    from bot import EDIT_IGNORE_KEYWORDS, _ignore_keywords_current_label, _owner_sub_number

    sub_id = int(context.user_data.get("edit_sub_id") or 0)
    sub = db.get_subscription(sub_id, user_id) if sub_id else None
    if not sub:
        await context.bot.send_message(user_id, t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END
    show_igdb, has_igdb = _igdb_kb_flags(db, user_id)
    current_raw = sub.ignore_keywords or ""
    has_keywords = bool(current_raw.strip())
    current = _ignore_keywords_current_label(current_raw, lang)
    if has_keywords:
        current = f"<code>{html.escape(current)}</code>"
    sub_num = _owner_sub_number(db, user_id, sub_id)
    await context.bot.send_message(
        user_id,
        t(
            "edit_ignore_keywords_prompt",
            lang,
            sub_id=sub_num,
            current=current,
            hint=t(
                "edit_ignore_keywords_hint_edit"
                if has_keywords
                else "edit_ignore_keywords_hint_empty",
                lang,
            ),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=ignore_keywords_keyboard(
            lang,
            as_cancel=True,
            use_global=bool(context.user_data.get("use_global_ignore")),
            show_igdb=show_igdb,
            has_igdb=has_igdb,
            has_words=has_keywords,
        ),
    )
    return EDIT_IGNORE_KEYWORDS


async def _resume_after_ignore_igdb(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    db: Database,
    via_callback: bool = False,
) -> int:
    mode = str(context.user_data.get("ignore_igdb_return") or "settings")
    if mode == "wizard":
        return await _resume_wizard_ignore_keywords(
            update, context, user_id=user_id, lang=lang, db=db
        )
    if mode == "edit":
        return await _resume_edit_ignore_keywords(
            update, context, user_id=user_id, lang=lang, db=db
        )
    return await _show_ignored_words_screen(
        update,
        context,
        user_id=user_id,
        lang=lang,
        db=db,
        via_callback=via_callback,
    )


async def _show_ignored_words_screen(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    db: Database,
    via_callback: bool = False,
) -> int:
    from bot import _ignore_keywords_current_label

    context.user_data["ignore_igdb_return"] = "settings"
    current_raw = db.get_global_ignore_keywords(user_id)
    cleaned = normalize_ignore_keywords(current_raw)
    if cleaned != current_raw:
        db.set_global_ignore_keywords(user_id, cleaned)
        current_raw = cleaned
    has_words = bool(current_raw.strip())
    igdb_ok = beta_features.is_enabled(db, user_id, IGNORE_IGDB_BETA_ID)
    igdb_entries = db.get_global_ignore_igdb(user_id) if igdb_ok else []
    has_igdb = bool(igdb_entries)
    current = _ignore_keywords_current_label(current_raw, lang)
    if has_words:
        current = f"<code>{html.escape(current)}</code>"
    text = t(
        "ignored_words_prompt",
        lang,
        current=current,
        hint=t(
            "ignored_words_hint_edit" if has_words else "ignored_words_hint_empty",
            lang,
        ),
    )
    markup = ignored_words_keyboard(
        lang, has_words=has_words, has_igdb=has_igdb, show_igdb=igdb_ok
    )
    if via_callback and update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except BadRequest:
            await context.bot.send_message(
                user_id, text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
    else:
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
    return _global_ignore_state()

async def open_settings_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from handlers.wizard import reject_menu_during_subscription_setup

    if await reject_menu_during_subscription_setup(
        update, context, menu_key="settings"
    ):
        return
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = reply_chat_id(update)
    # Inline panel — sticky stays main; optional pulse may refresh labels (Android).
    await context.bot.send_message(
        chat_id,
        t("menu_settings", lang),
        reply_markup=_settings_inline(lang, db, user_id),
    )
    await _pulse_reply_keyboard(
        context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )


async def _dismiss_inline_panel(query) -> None:
    try:
        await query.delete_message()
    except BadRequest:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass


async def _ack_inline_panel(query) -> None:
    try:
        await query.edit_message_text("✓")
    except BadRequest:
        pass


async def _send_bot_settings_screen(
    bot, chat_id: int, db: Database, user_id: int, lang: str
) -> None:
    from i18n import bot_settings_menu_inline

    await bot.send_message(
        chat_id,
        t("menu_bot_settings", lang),
        reply_markup=bot_settings_menu_inline(lang),
    )


async def open_bot_settings_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = reply_chat_id(update)
    await _send_bot_settings_screen(context.bot, chat_id, db, user_id, lang)


async def open_topics_support_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from i18n import topics_support_keyboard

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = reply_chat_id(update)
    enabled = db.is_topics_enabled(user_id)
    await context.bot.send_message(
        chat_id,
        t("topics_support_on" if enabled else "topics_support_off", lang),
        reply_markup=topics_support_keyboard(
            lang, enabled=enabled, with_back_bot_settings=True
        ),
    )


async def on_topics_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot_helpers import _pulse_reply_keyboard
    from dm_topics import (
        ensure_all_user_topics,
        ensure_bot_topic_settings,
        strip_alert_topic_reply_keyboards,
        user_has_stored_forum_topics,
    )
    from i18n import topics_support_delete_keyboard, topics_support_keyboard

    query = update.callback_query
    if not query:
        return
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    data = query.data or ""
    from_intro = data.startswith("topics:intro")
    cb = "topics:intro_toggle" if from_intro else "topics:toggle"
    enabled = not db.is_topics_enabled(user_id)
    if enabled:
        await ensure_bot_topic_settings(context.bot)
        created = await ensure_all_user_topics(
            context.bot, db, user_id, lang=lang
        )
        if created == 0:
            await query.edit_message_text(
                t("topics_support_create_failed", lang),
                reply_markup=topics_support_keyboard(
                    lang,
                    enabled=False,
                    callback_data=cb,
                    with_main_menu=from_intro,
                    with_back_bot_settings=not from_intro,
                ),
            )
            return
        db.set_topics_enabled(user_id, True)
        text = t("topics_support_on", lang)
    else:
        # Like streamer-topic disable: offer to delete Telegram topics first.
        if user_has_stored_forum_topics(db, user_id):
            await query.edit_message_text(
                t("topics_support_delete_ask", lang),
                reply_markup=topics_support_delete_keyboard(
                    lang, from_intro=from_intro
                ),
            )
            return
        db.set_topics_enabled(user_id, False)
        text = t("topics_support_off", lang)
    await query.edit_message_text(
        text,
        reply_markup=topics_support_keyboard(
            lang,
            enabled=enabled,
            callback_data=cb,
            with_main_menu=from_intro,
            with_back_bot_settings=not from_intro,
        ),
    )
    chat_id = query.message.chat_id if query.message else user_id
    # One-shot strip from Эфир / other alert topics; menu stays in General.
    if enabled:
        await strip_alert_topic_reply_keyboards(
            context.bot, db, user_id, force=True
        )
    if from_intro:
        await _pulse_reply_keyboard(
            context.bot, chat_id, _menu(lang, user_id), db=db, user_id=user_id
        )


async def on_topics_delete_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Disable topic support; optionally delete Telegram forum topics."""
    from bot_helpers import _pulse_reply_keyboard
    from dm_topics import delete_all_user_forum_topics
    from i18n import topics_support_keyboard

    query = update.callback_query
    if not query:
        return
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    data = query.data or ""
    from_intro = "intro_delete" in data
    delete_topics = data.endswith("_yes")
    db.set_topics_enabled(user_id, False)
    if delete_topics:
        failed = await delete_all_user_forum_topics(context.bot, db, user_id)
        text = t(
            "topics_support_delete_failed" if failed else "topics_support_off_deleted",
            lang,
        )
    else:
        text = t("topics_support_off", lang)
    cb = "topics:intro_toggle" if from_intro else "topics:toggle"
    await query.edit_message_text(
        text,
        reply_markup=topics_support_keyboard(
            lang,
            enabled=False,
            callback_data=cb,
            with_main_menu=from_intro,
            with_back_bot_settings=not from_intro,
        ),
    )
    if from_intro:
        chat_id = query.message.chat_id if query.message else user_id
        await _pulse_reply_keyboard(
            context.bot, chat_id, _menu(lang, user_id), db=db, user_id=user_id
        )


async def open_auth_tokens_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from i18n import auth_tokens_menu_inline

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    await context.bot.send_message(
        reply_chat_id(update),
        t("auth_tokens_menu", lang),
        reply_markup=auth_tokens_menu_inline(lang),
    )


async def on_auth_tokens_revoke_twitch(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from handlers.background_jobs import sync_optional_jobs
    from i18n import auth_tokens_menu_inline
    from oauth_tokens import revoke_twitch_oauth_tokens

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    revoke_twitch_oauth_tokens(db, user_id)
    sync_optional_jobs(context.application.job_queue, db)
    await context.bot.send_message(
        reply_chat_id(update),
        t("auth_tokens_revoked_twitch", lang),
        reply_markup=auth_tokens_menu_inline(lang),
    )


async def on_auth_tokens_revoke_donationalerts(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from i18n import auth_tokens_menu_inline
    from oauth_tokens import revoke_donationalerts_oauth_tokens

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    revoke_donationalerts_oauth_tokens(db, user_id)
    await context.bot.send_message(
        reply_chat_id(update),
        t("auth_tokens_revoked_donationalerts", lang),
        reply_markup=auth_tokens_menu_inline(lang),
    )


async def on_menu_bot_settings(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Bot-settings panel navigation (language/ignore are Conversation entries)."""
    from handlers.stream_defaults import open_stream_defaults_editor
    from i18n import auth_tokens_menu_inline, bot_settings_menu_inline

    query = update.callback_query
    if not query:
        return
    await query.answer()
    action = (query.data or "").split(":", 1)[-1]
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if action == "back":
        try:
            await query.edit_message_text(
                t("menu_settings", lang),
                reply_markup=_settings_inline(lang, db, user_id),
            )
        except BadRequest:
            await _dismiss_inline_panel(query)
            await open_settings_menu(update, context)
        return
    if action == "show":
        try:
            await query.edit_message_text(
                t("menu_bot_settings", lang),
                reply_markup=bot_settings_menu_inline(lang),
            )
        except BadRequest:
            await _ack_inline_panel(query)
            await open_bot_settings_menu(update, context)
        return
    if action == "auth_tokens":
        try:
            await query.edit_message_text(
                t("auth_tokens_menu", lang),
                reply_markup=auth_tokens_menu_inline(lang),
            )
        except BadRequest:
            await _ack_inline_panel(query)
            await open_auth_tokens_menu(update, context)
        return
    if action == "topics_support":
        await _ack_inline_panel(query)
        await open_topics_support_menu(update, context)
        return
    if action == "default_alert_settings":
        await _ack_inline_panel(query)
        await open_stream_defaults_editor(update, context)
        return


async def on_menu_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from i18n import bot_settings_menu_inline

    query = update.callback_query
    if not query:
        return
    await query.answer()
    action = (query.data or "").split(":", 1)[-1]
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    if action == "back":
        try:
            await query.edit_message_text(
                t("menu_bot_settings", lang),
                reply_markup=bot_settings_menu_inline(lang),
            )
        except BadRequest:
            await _dismiss_inline_panel(query)
            await open_bot_settings_menu(update, context)
        return
    await _ack_inline_panel(query)
    if action == "revoke_twitch":
        await on_auth_tokens_revoke_twitch(update, context)
        return
    if action == "revoke_donationalerts":
        await on_auth_tokens_revoke_donationalerts(update, context)


async def open_other_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from handlers.wizard import reject_menu_during_subscription_setup
    from i18n import other_menu_inline

    if await reject_menu_during_subscription_setup(
        update, context, menu_key="other"
    ):
        return
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    chat_id = reply_chat_id(update)
    db: Database = context.application.bot_data["db"]
    # Inline panel — sticky stays main; optional pulse may refresh labels (Android).
    await context.bot.send_message(
        chat_id,
        t("menu_other", lang),
        reply_markup=other_menu_inline(lang, user_id=user_id, db=db),
    )
    await _pulse_reply_keyboard(
        context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )


async def on_menu_other_conv_entry(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.game_info import start_game_info
    from handlers.stream_schedule import start_stream_schedule
    from handlers.vod_proxy import start_vod_proxy
    from handlers.watch import start_watch_lucky

    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()
    try:
        await query.edit_message_text("✓")
    except BadRequest:
        pass
    context.user_data.clear()
    action = (query.data or "").split(":", 1)[-1]
    if action == "watch":
        return await start_watch_lucky(update, context)
    if action == "game_info":
        return await start_game_info(update, context)
    if action == "vod_proxy":
        return await start_vod_proxy(update, context)
    return await start_stream_schedule(update, context)


async def on_menu_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline Other panel actions (same features as reply other_menu)."""
    from handlers.ai_clips import start_ai_clips
    from handlers.channel_stats import start_channel_stats
    from handlers.follow_monitor import open_follow_monitor_menu

    query = update.callback_query
    if not query:
        return
    await query.answer()
    action = (query.data or "").split(":", 1)[-1]
    if action not in (
        "follow_monitor",
        "ai_clips",
        "whisper_alerts",
        "chat",
        "channel_stats",
        "audio_watch",
    ):
        return
    try:
        await query.edit_message_text("✓")
    except BadRequest:
        pass
    context.user_data.clear()
    if action == "follow_monitor":
        await open_follow_monitor_menu(update, context)
        return
    if action == "ai_clips":
        await start_ai_clips(update, context)
        return
    if action == "whisper_alerts":
        await open_whisper_alerts_menu(update, context)
        return
    if action == "chat":
        await open_stream_chat(update, context)
        return
    if action == "audio_watch":
        from handlers.audio_watch import open_audio_watch

        await open_audio_watch(update, context)
        return
    await start_channel_stats(update, context)


async def on_menu_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline Settings panel actions."""
    from bot import open_premium_from_settings
    from handlers.partner import open_partner_menu
    from handlers.subscriptions import open_sync_settings

    query = update.callback_query
    if not query:
        return
    await query.answer()
    action = (query.data or "").split(":", 1)[-1]
    try:
        await query.edit_message_text("✓")
    except BadRequest:
        pass
    if action == "premium":
        await open_premium_from_settings(update, context)
        return
    if action == "sync_subs":
        await open_sync_settings(update, context)
        return
    if action == "bot_settings":
        await open_bot_settings_menu(update, context)
        return
    if action == "beta_mode":
        await open_beta_mode_menu(update, context)
        return
    if action == "sys_notifications":
        await open_sys_notifications_menu(update, context)
        return
    if action == "partner":
        await open_partner_menu(update, context)

async def open_stream_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/chat and plain-text Chat fallback — one inline WebApp button (no extra menu noise)."""
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    from chat_webapp import BETA_FEATURE_ID, chat_webapp_url, stream_chat_open_markup

    if not beta_features.is_enabled(db, user_id, BETA_FEATURE_ID):
        await update.effective_message.reply_text(
            t("chat_beta_required", lang),
            reply_markup=other_menu_inline(lang, user_id=user_id, db=db),
        )
        return
    open_url = chat_webapp_url(
        lang=lang if lang in SUPPORTED_LOCALES else None,
        user_id=user_id,
    )
    if not open_url:
        await update.effective_message.reply_text(
            t("chat_beta_required", lang),
            reply_markup=other_menu_inline(lang, user_id=user_id, db=db),
        )
        return
    await sync_stream_chat_menu_button(context.bot, db, user_id)
    await update.effective_message.reply_text(
        t("chat_open_hint", lang),
        reply_markup=stream_chat_open_markup(
            lang, open_url, private=is_private_chat(update)
        ),
    )

async def start_language_change(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    context.user_data["after_lang"] = "bot_settings"
    await update.effective_message.reply_text(
        t("lang_pick", lang),
        reply_markup=language_keyboard(lang),
    )
    return _lang_select_state()

def _sys_notifications_menu_text(lang: str, user_id: int) -> str:
    key = (
        "sys_notifications_menu_admin"
        if beta_features.is_admin(user_id)
        else "sys_notifications_menu"
    )
    return t(key, lang)


async def open_sys_notifications_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    await update.effective_message.reply_text(
        _sys_notifications_menu_text(lang, user_id),
        reply_markup=sys_notifications_keyboard(
            lang,
            updates_enabled=db.get_receive_bot_updates(user_id),
            availability_enabled=db.get_receive_availability_updates(user_id),
            other_enabled=db.get_receive_other_updates(user_id),
            promo_enabled=db.get_receive_promo_updates(user_id),
            sync_enabled=db.get_receive_sync_updates(user_id),
            beta_enabled=db.get_receive_beta_updates(user_id),
        ),
    )

def _beta_mode_features_block(
    db: Database, user_id: int, lang: str
) -> tuple[str, list[tuple[str, str, bool, str]]]:
    features = beta_features.list_features()
    if not features:
        return t("beta_mode_empty", lang), []
    lines: list[str] = []
    kb_rows: list[tuple[str, str, bool, str]] = []
    for feat in features:
        title = t(feat.title_key, lang)
        desc = t(feat.description_key, lang)
        enrolled = beta_features.is_enrolled(db, user_id, feat.id)
        lines.append(f"<b>{html.escape(title)}</b>\n{html.escape(desc)}")
        kb_rows.append(
            (
                feat.id,
                title,
                enrolled,
                beta_features.issue_url(feat, user_id=user_id),
            )
        )
    block = "\n\n".join(lines)
    if beta_features.is_admin(user_id) and not demo_mode.is_active(user_id):
        block += f"\n\n<i>{html.escape(t('beta_mode_admin_note', lang))}</i>"
    return block, kb_rows

async def open_beta_mode_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    analytics.capture(user_id, "beta_menu_opened")
    features_block, kb_rows = _beta_mode_features_block(db, user_id, lang)
    text = t("beta_mode_menu", lang, features_block=features_block)
    markup = beta_mode_keyboard(lang, kb_rows) if kb_rows else None
    await update.effective_message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )

async def on_beta_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    data = query.data or ""
    prefix = "beta:toggle:"
    if not data.startswith(prefix):
        await query.answer()
        return
    feature_id = data[len(prefix) :].strip()
    feat = beta_features.get_feature(feature_id)
    if feat is None or feat.stage not in ("alpha", "beta"):
        await query.answer()
        return
    title = t(feat.title_key, lang)
    enrolled = beta_features.is_enrolled(db, user_id, feature_id)
    new_state = not enrolled
    had_enrollment = db.user_has_beta_enrollment(user_id)
    db.set_beta_enrollment(user_id, feature_id, new_state)
    if new_state and not had_enrollment:
        db.set_receive_beta_updates(user_id, True)
    analytics.capture(
        user_id,
        "beta_feature_opt_in" if new_state else "beta_feature_opt_out",
        {"feature_id": feature_id, "premium_feature_id": feat.premium_feature_id or ""},
    )
    if feature_id == "drops-alerts" and not new_state:
        from handlers.drops import maybe_clear_drops_digest_after_beta_exit

        await maybe_clear_drops_digest_after_beta_exit(context.bot, db, user_id)
    if feature_id == "follow-monitor" and not new_state:
        from handlers.follow_monitor import maybe_stop_follow_monitor_after_beta_exit

        await maybe_stop_follow_monitor_after_beta_exit(
            context.bot,
            db,
            user_id,
            job_queue=context.application.job_queue,
        )
    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(context.application.job_queue, db)
    if feature_id == "stream-chat":
        await sync_stream_chat_menu_button(context.bot, db, user_id)
        chat_id = reply_chat_id(update)
        if new_state:
            from chat_webapp import chat_webapp_url, stream_chat_open_markup

            open_url = chat_webapp_url(
                lang=lang if lang in SUPPORTED_LOCALES else None,
                user_id=user_id,
            )
            if open_url:
                await context.bot.send_message(
                    chat_id,
                    t("chat_open_hint", lang),
                    reply_markup=stream_chat_open_markup(
                        lang, open_url, private=is_private_chat(update)
                    ),
                )
        await _pulse_reply_keyboard(context.bot, chat_id, _menu(lang, user_id))
    toast = t(
        "beta_mode_opt_in" if new_state else "beta_mode_opt_out",
        lang,
        name=title,
    )
    await query.answer()
    features_block, kb_rows = _beta_mode_features_block(db, user_id, lang)
    text = t("beta_mode_menu", lang, features_block=features_block)
    try:
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=beta_mode_keyboard(lang, kb_rows),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except BadRequest:
        pass
    await context.bot.send_message(
        reply_chat_id(update),
        toast,
        reply_markup=_settings_inline(lang, db, user_id),
    )

async def start_ignored_words(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not await prem.has_feature(context.bot, db, user_id, "ignore_keywords"):
        from premium_handlers import send_premium_screen

        await update.effective_message.reply_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await send_premium_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="settings_ignore",
            feature="ignore_keywords",
        )
        return ConversationHandler.END
    # Inline Cancel only — no reply pulse (deleting the carrier drops the menu on many clients).
    return await _show_ignored_words_screen(
        update, context, user_id=user_id, lang=lang, db=db
    )

async def receive_ignored_words(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    text = (update.effective_message.text or "").strip()
    if text in all_wizard_nav_buttons() or is_menu_button(text):
        await _send_bot_settings_screen(
            context.bot, reply_chat_id(update), db, user_id, lang
        )
        context.user_data.clear()
        return ConversationHandler.END
    added = normalize_ignore_keywords(text)
    if not added:
        await update.effective_message.reply_text(t("ignored_words_hint_empty", lang))
        return _global_ignore_state()
    keywords = merge_ignore_keywords(db.get_global_ignore_keywords(user_id), added)
    db.set_global_ignore_keywords(user_id, keywords)
    await update.effective_message.reply_text(t("ignored_words_saved", lang))
    await _send_bot_settings_screen(
        context.bot, reply_chat_id(update), db, user_id, lang
    )
    context.user_data.clear()
    return ConversationHandler.END

async def receive_ignored_words_clear(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_global_ignore_keywords(user_id, "")
    await query.edit_message_text("✓")
    await context.bot.send_message(user_id, t("ignored_words_cleared", lang))
    await _send_bot_settings_screen(context.bot, user_id, db, user_id, lang)
    context.user_data.clear()
    return ConversationHandler.END

async def receive_ignored_words_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    await query.edit_message_text("✓")
    await _send_bot_settings_screen(context.bot, user_id, db, user_id, lang)
    context.user_data.clear()
    return ConversationHandler.END


async def start_ignore_igdb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not beta_features.is_enabled(db, user_id, IGNORE_IGDB_BETA_ID):
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db, via_callback=True
        )
    from handlers.background_jobs import sync_optional_jobs
    from igdb_dumps import sync_needed

    sync_optional_jobs(context.application.job_queue, db)
    # Admins get the UI without beta enrollment; ensure ignore dump tables exist.
    if db.igdb_table_count("igdb_companies") <= 0:

        async def _kick_ignore_dumps() -> None:
            twitch = context.application.bot_data["twitch"]
            await asyncio.to_thread(sync_needed, db, twitch, force=False)

        asyncio.create_task(_kick_ignore_dumps())
    context.user_data.pop("ignore_igdb_candidates", None)
    await query.edit_message_text(
        t("ignore_igdb_prompt", lang),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("ignored_words_cancel", lang),
                        callback_data="ignore_igdb:cancel",
                    )
                ]
            ]
        ),
    )
    return _global_ignore_igdb_state()


async def receive_ignore_igdb_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not beta_features.is_enabled(db, user_id, IGNORE_IGDB_BETA_ID):
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db
        )
    text = (update.effective_message.text or "").strip()
    if text in all_wizard_nav_buttons() or is_menu_button(text):
        mode = str(context.user_data.get("ignore_igdb_return") or "settings")
        if mode in ("wizard", "edit"):
            return await _resume_after_ignore_igdb(
                update, context, user_id=user_id, lang=lang, db=db
            )
        await context.bot.send_message(
            reply_chat_id(update),
            t("menu_settings", lang),
            reply_markup=_settings_inline(lang, db, user_id),
        )
        context.user_data.clear()
        return ConversationHandler.END
    if not text:
        return _global_ignore_igdb_state()
    if len(db.get_global_ignore_igdb(user_id)) >= IGNORE_IGDB_MAX:
        await update.effective_message.reply_text(
            t("ignore_igdb_full", lang, max=IGNORE_IGDB_MAX),
        )
        return _global_ignore_igdb_state()
    twitch: TwitchClient = context.application.bot_data["twitch"]
    try:
        found = await asyncio.to_thread(twitch.igdb_search_ignore_entities, text)
    except Exception:
        logger.exception("ignore IGDB search failed")
        await update.effective_message.reply_text(t("ignore_igdb_unavailable", lang))
        return _global_ignore_igdb_state()
    if not found:
        await update.effective_message.reply_text(
            t("ignore_igdb_not_found", lang, query=text),
        )
        return _global_ignore_igdb_state()
    context.user_data["ignore_igdb_candidates"] = found
    await update.effective_message.reply_text(
        t("ignore_igdb_pick", lang),
        reply_markup=ignore_igdb_pick_keyboard(lang, found),
    )
    return _global_ignore_igdb_state()


async def receive_ignore_igdb_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not beta_features.is_enabled(db, user_id, IGNORE_IGDB_BETA_ID):
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db
        )
    data = query.data or ""
    if data == "ignore_igdb:cancel":
        await query.edit_message_text("✓")
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db
        )
    if data.startswith("ignore_igdb:pick:"):
        try:
            idx = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return _global_ignore_igdb_state()
        candidates = list(context.user_data.get("ignore_igdb_candidates") or [])
        if idx < 0 or idx >= len(candidates):
            return _global_ignore_igdb_state()
        entry = candidates[idx]
        stored = parse_ignore_igdb_entries(db.get_global_ignore_igdb(user_id))
        key = (entry["kind"], int(entry["id"]))
        if any((e["kind"], int(e["id"])) == key for e in stored):
            await query.edit_message_text(t("ignore_igdb_duplicate", lang))
            return await _resume_after_ignore_igdb(
                update, context, user_id=user_id, lang=lang, db=db
            )
        if len(stored) >= IGNORE_IGDB_MAX:
            await query.edit_message_text(
                t("ignore_igdb_full", lang, max=IGNORE_IGDB_MAX)
            )
            return await _resume_after_ignore_igdb(
                update, context, user_id=user_id, lang=lang, db=db
            )
        stored.append(
            {
                "kind": entry["kind"],
                "id": int(entry["id"]),
                "name": str(entry.get("name") or ""),
            }
        )
        db.set_global_ignore_igdb(user_id, stored)
        context.user_data.pop("ignore_igdb_candidates", None)
        await query.edit_message_text(
            t(
                "ignore_igdb_saved",
                lang,
                label=html.escape(_ignore_igdb_label(entry, lang)),
            ),
            parse_mode=ParseMode.HTML,
        )
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db
        )
    return _global_ignore_igdb_state()


async def start_ignore_igdb_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not beta_features.is_enabled(db, user_id, IGNORE_IGDB_BETA_ID):
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db, via_callback=True
        )
    entries = db.get_global_ignore_igdb(user_id)
    if not entries:
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db, via_callback=True
        )
    context.user_data["ignore_igdb_del_sel"] = set()
    await query.edit_message_text(
        t("ignore_igdb_delete_prompt", lang),
        reply_markup=ignore_igdb_delete_keyboard(lang, entries, set()),
    )
    return _global_ignore_igdb_del_state()


async def receive_ignore_igdb_delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    data = query.data or ""
    entries = db.get_global_ignore_igdb(user_id)
    selected: set[int] = set(context.user_data.get("ignore_igdb_del_sel") or set())

    if data == "ignore_igdb_del:cancel":
        await query.answer()
        context.user_data.pop("ignore_igdb_del_sel", None)
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db, via_callback=True
        )
    if data == "ignore_igdb_del:clear":
        await query.answer()
        selected = set()
        context.user_data["ignore_igdb_del_sel"] = selected
        await query.edit_message_reply_markup(
            reply_markup=ignore_igdb_delete_keyboard(lang, entries, selected)
        )
        return _global_ignore_igdb_del_state()
    if data.startswith("ignore_igdb_del:sel:"):
        await query.answer()
        try:
            idx = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return _global_ignore_igdb_del_state()
        if idx in selected:
            selected.discard(idx)
        else:
            selected.add(idx)
        context.user_data["ignore_igdb_del_sel"] = selected
        await query.edit_message_reply_markup(
            reply_markup=ignore_igdb_delete_keyboard(lang, entries, selected)
        )
        return _global_ignore_igdb_del_state()
    if data == "ignore_igdb_del:go":
        if not selected:
            await query.answer(t("ignore_igdb_delete_none", lang), show_alert=True)
            return _global_ignore_igdb_del_state()
        await query.answer()
        kept = [e for i, e in enumerate(entries) if i not in selected]
        removed = len(entries) - len(kept)
        db.set_global_ignore_igdb(user_id, kept)
        context.user_data.pop("ignore_igdb_del_sel", None)
        await query.edit_message_text(t("ignore_igdb_deleted", lang, count=removed))
        return await _resume_after_ignore_igdb(
            update, context, user_id=user_id, lang=lang, db=db
        )
    await query.answer()
    return _global_ignore_igdb_del_state()

def _whisper_alerts_ready() -> bool:
    from config import twitch_eventsub_callback_url, twitch_oauth_redirect_uri

    return bool(twitch_oauth_redirect_uri() and twitch_eventsub_callback_url())

def _enable_whisper_eventsub(
    db: Database,
    twitch: TwitchClient,
    owner_id: int,
    *,
    refresh: str,
    twitch_user_id: str,
    twitch_login: str,
) -> str:
    from eventsub import eventsub_callback_url, eventsub_secret

    callback = eventsub_callback_url()
    if not callback:
        raise RuntimeError("no_callback")
    sub_id = twitch.create_whisper_eventsub(
        user_id=twitch_user_id,
        callback=callback,
        secret=eventsub_secret(),
    )
    db.upsert_whisper_alert(
        owner_id,
        enabled=True,
        twitch_user_id=twitch_user_id,
        twitch_login=twitch_login,
        refresh_token=refresh,
        eventsub_id=sub_id,
    )
    return sub_id

async def _send_whisper_oauth_prompt(
    bot: Any,
    twitch: TwitchClient,
    user_id: int,
    lang: str,
) -> None:
    from config import twitch_oauth_redirect_uri
    from health import create_pending_login_state

    if not _whisper_alerts_ready():
        await bot.send_message(user_id, t("whisper_alerts_oauth_unavailable", lang))
        return
    redirect = twitch_oauth_redirect_uri()
    state = create_pending_login_state(user_id, lang, purpose="whispers")
    url = twitch.build_authorize_url(
        redirect_uri=redirect, state=state, force_verify=True
    )
    await bot.send_message(
        user_id,
        with_oauth_legal(t("whisper_alerts_oauth_prompt", lang), lang),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("whisper_alerts_oauth_button", lang), url=url
                    )
                ]
            ]
        ),
    )

async def open_whisper_alerts_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    row = db.get_whisper_alert(user_id)
    enabled = bool(row and row.enabled)
    await update.effective_message.reply_text(
        t("whisper_alerts_screen", lang),
        parse_mode=ParseMode.HTML,
        reply_markup=whisper_alerts_keyboard(lang, enabled=enabled),
    )

async def on_whisper_alerts_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from twitch import WHISPERS_SCOPE

    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    row = db.get_whisper_alert(user_id)
    currently_on = bool(row and row.enabled)
    if currently_on:
        await query.answer()
        if row and row.eventsub_id:
            try:
                twitch.delete_eventsub_subscription(row.eventsub_id)
            except Exception as exc:
                _log_whisper_eventsub_delete_failed(type(exc).__name__)
        db.set_whisper_alert_enabled(user_id, False, eventsub_id="")
        analytics.capture(user_id, "whisper_alerts_toggled", {"enabled": False})
        await query.edit_message_reply_markup(
            reply_markup=whisper_alerts_keyboard(lang, enabled=False)
        )
        return
    if not _whisper_alerts_ready():
        await query.answer()
        await context.bot.send_message(
            user_id, t("whisper_alerts_oauth_unavailable", lang)
        )
        return
    if not row or not row.refresh_token:
        await query.answer()
        await _send_whisper_oauth_prompt(context.bot, twitch, user_id, lang)
        return
    try:
        token_data = twitch.refresh_user_token(row.refresh_token)
        access = token_data.get("access_token") or ""
        refresh = token_data.get("refresh_token") or row.refresh_token
        if not access or not twitch.token_has_scope(access, WHISPERS_SCOPE):
            await query.answer()
            await _send_whisper_oauth_prompt(context.bot, twitch, user_id, lang)
            return
        user = twitch.get_token_user(access) or {}
        twitch_user_id = str(user.get("id") or row.twitch_user_id)
        twitch_login = str(user.get("login") or row.twitch_login)
        _enable_whisper_eventsub(
            db,
            twitch,
            user_id,
            refresh=refresh,
            twitch_user_id=twitch_user_id,
            twitch_login=twitch_login,
        )
    except Exception as exc:
        _log_whisper_enable_failed(type(exc).__name__)
        await query.answer()
        await _send_whisper_oauth_prompt(context.bot, twitch, user_id, lang)
        return
    await query.answer()
    analytics.capture(user_id, "whisper_alerts_toggled", {"enabled": True})
    await query.edit_message_reply_markup(
        reply_markup=whisper_alerts_keyboard(lang, enabled=True)
    )

async def sync_stream_chat_menu_button(bot: Any, db: Database, user_id: int) -> None:
    """Keep the private-chat Menu Button on Telegram command menu (not WebApp Chat)."""
    from handlers.delivery import (
        _is_chat_unreachable_error,
        _is_user_blocked_error,
        apply_user_blocked,
    )

    if db.is_bot_blocked(user_id):
        return

    menu_button = MenuButtonCommands()
    # Transient Telegram blips (ReadError etc.); RetryAfter still bubbles for bulk.
    # BadRequest before NetworkError: in PTB, BadRequest subclasses NetworkError.
    attempts = 3
    for attempt in range(attempts):
        try:
            await bot.set_chat_menu_button(chat_id=user_id, menu_button=menu_button)
            return
        except RetryAfter:
            raise
        except (Forbidden, BadRequest) as exc:
            # Deactivated / blocked / chat gone — mark and stop retrying forever.
            if _is_user_blocked_error(exc) or _is_chat_unreachable_error(exc):
                apply_user_blocked(
                    db,
                    user_id,
                    source="stream_chat_menu",
                    properties={"op": "set_chat_menu_button"},
                    analytics_event="bot_unreachable_detected",
                )
                logger.warning(
                    "Stream-chat menu sync skipped for unreachable user %s: %s",
                    user_id,
                    exc,
                )
                return
            logger.exception(
                "Failed to sync stream-chat menu button for %s", user_id
            )
            analytics.capture_exception(
                exc,
                user_id=user_id,
                properties={
                    "handler": "handlers.settings.sync_stream_chat_menu_button",
                    "op": "set_chat_menu_button",
                },
            )
            return
        except NetworkError:
            if attempt + 1 >= attempts:
                logger.exception(
                    "Failed to sync stream-chat menu button for %s", user_id
                )
                return
            await asyncio.sleep(0.5 * (attempt + 1))
        except Exception as exc:
            logger.exception("Failed to sync stream-chat menu button for %s", user_id)
            analytics.capture_exception(
                exc,
                user_id=user_id,
                properties={
                    "handler": "handlers.settings.sync_stream_chat_menu_button",
                    "op": "set_chat_menu_button",
                },
            )
            return


async def set_default_stream_chat_menu_button(bot: Any) -> None:
    """Bot-wide default Menu Button: command list (new private chats inherit it)."""
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception:
        logger.exception("Failed to set default stream-chat menu button")


def _private_bot_commands(lang: str) -> list[BotCommand]:
    """Slash commands in the private Menu Button — same order as main reply keyboard."""
    return [
        BotCommand("start", t("cmd_start_desc", lang)[:256]),
        BotCommand("new", t("cmd_new_desc", lang)[:256]),
        BotCommand("import", t("cmd_import_desc", lang)[:256]),
        BotCommand("list", t("cmd_list_desc", lang)[:256]),
        BotCommand("history", t("cmd_history_desc", lang)[:256]),
        BotCommand("other", t("cmd_other_desc", lang)[:256]),
        BotCommand("settings", t("cmd_settings_desc", lang)[:256]),
        BotCommand("help", t("cmd_help_desc", lang)[:256]),
    ]


def _admin_private_bot_commands(lang: str) -> list[BotCommand]:
    """Private commands for ADMIN_USER_IDS — includes /admin (not in the public list)."""
    return [
        *_private_bot_commands(lang),
        BotCommand("admin", t("cmd_admin_desc", lang)[:256]),
    ]


async def ensure_private_bot_commands(bot: Any) -> None:
    """Register private-chat commands so MenuButtonCommands is visible on clients.

    ``/admin`` is registered only under ``BotCommandScopeChat`` for each
    ``ADMIN_USER_IDS`` private chat — other users never see it in the menu.
    """
    from config import ADMIN_USER_IDS

    scopes = (BotCommandScopeAllPrivateChats(), None)
    for lang in SUPPORTED_LOCALES:
        language_code = None if lang == "en" else lang
        commands = _private_bot_commands(lang)
        for scope in scopes:
            try:
                kwargs: dict[str, Any] = {"language_code": language_code}
                if scope is not None:
                    kwargs["scope"] = scope
                await bot.set_my_commands(commands, **kwargs)
            except Exception:
                logger.exception(
                    "setMyCommands private menu failed lang=%s scope=%s",
                    lang,
                    getattr(scope, "type", "default"),
                )
        for admin_id in ADMIN_USER_IDS:
            try:
                await bot.set_my_commands(
                    _admin_private_bot_commands(lang),
                    scope=BotCommandScopeChat(chat_id=int(admin_id)),
                    language_code=language_code,
                )
            except Exception:
                logger.exception(
                    "setMyCommands admin /admin failed lang=%s admin_id=%s",
                    lang,
                    admin_id,
                )


async def sync_all_stream_chat_menu_buttons(bot: Any, db: Database) -> None:
    """Per-chat Menu Button for known users (clears leftover WebApp Chat)."""
    from config import is_job_leader
    from health import is_ready

    user_ids = sorted({int(uid) for uid in db.get_notify_user_ids()})
    ok = 0
    skipped = 0
    started_ready = is_ready()
    for user_id in user_ids:
        if not is_job_leader() or (started_ready and not is_ready()):
            logger.info(
                "stream-chat menu button bulk sync stopped: ready=%s leader=%s",
                is_ready(),
                is_job_leader(),
            )
            return
        if db.is_bot_blocked(user_id):
            skipped += 1
            continue
        try:
            await sync_stream_chat_menu_button(bot, db, user_id)
            ok += 1
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            try:
                await sync_stream_chat_menu_button(bot, db, user_id)
                ok += 1
            except Exception:
                logger.exception("Retry failed stream-chat menu button for %s", user_id)
        # ponytail: ~20 setChatMenuButton/s; ceiling = Telegram flood control.
        await asyncio.sleep(0.05)
    logger.info(
        "stream-chat menu button bulk sync done: ok=%s skipped_blocked=%s total=%s",
        ok,
        skipped,
        len(user_ids),
    )


async def ensure_stream_chat_menu_buttons_for_all(bot: Any, db: Database) -> None:
    """Private commands + Menu Button + one bulk pass over users."""
    await ensure_private_bot_commands(bot)
    await set_default_stream_chat_menu_button(bot)
    await sync_all_stream_chat_menu_buttons(bot, db)

async def complete_chat_oauth(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    if error:
        await application.bot.send_message(
            owner_id,
            t("chat_oauth_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    info = token_info or {}
    refresh = info.get("refresh_token") or ""
    twitch_user_id = info.get("twitch_user_id") or ""
    twitch_login = info.get("twitch_login") or ""
    if not refresh or not twitch_user_id:
        await application.bot.send_message(
            owner_id,
            t("chat_oauth_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    apply_oauth_success_tokens(db, owner_id, info)
    await restore_after_twitch_oauth(application, owner_id)
    db.upsert_chat_auth(
        owner_id,
        twitch_user_id=twitch_user_id,
        twitch_login=twitch_login,
        refresh_token=refresh,
    )
    analytics.capture(owner_id, "stream_chat_oauth_linked", {"twitch_login": twitch_login})
    await application.bot.send_message(
        owner_id,
        t("chat_oauth_done", lang),
        reply_markup=_menu(lang, owner_id),
    )

async def complete_whisper_oauth(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    db: Database = application.bot_data["db"]
    twitch: TwitchClient = application.bot_data["twitch"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    if error:
        key = (
            "oauth_denied"
            if error == "access_denied"
            else "whisper_alerts_failed"
        )
        await application.bot.send_message(
            owner_id,
            t(key, lang),
            reply_markup=_settings_inline(lang, db, owner_id),
        )
        return
    info = token_info or {}
    if not info.get("access_token") or not info.get("twitch_user_id"):
        _log_whisper_oauth_missing_fields()
        await application.bot.send_message(
            owner_id,
            t("whisper_alerts_failed", lang),
            reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
        )
        return
    refresh = info.get("refresh_token") or ""
    twitch_user_id = info.get("twitch_user_id") or ""
    twitch_login = info.get("twitch_login") or ""
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    apply_oauth_success_tokens(db, owner_id, info)
    await restore_after_twitch_oauth(application, owner_id)
    try:
        _enable_whisper_eventsub(
            db,
            twitch,
            owner_id,
            refresh=refresh,
            twitch_user_id=twitch_user_id,
            twitch_login=twitch_login,
        )
    except Exception as exc:
        # Avoid logger.exception — access/refresh may sit in locals.
        _log_whisper_eventsub_failed(type(exc).__name__)
        await application.bot.send_message(
            owner_id,
            t("whisper_alerts_failed", lang),
            reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
        )
        return
    analytics.capture(owner_id, "whisper_alerts_toggled", {"enabled": True})
    await application.bot.send_message(
        owner_id,
        t("whisper_alerts_enabled", lang),
        reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
    )

async def notify_whisper_received(application: Application, event: Any) -> None:
    from eventsub import format_whisper_alert, whisper_conversation_url

    db: Database = application.bot_data["db"]
    to_user_id = str(getattr(event, "to_user_id", "") or "")
    from_user_id = str(getattr(event, "from_user_id", "") or "")
    if not to_user_id or (from_user_id and from_user_id == to_user_id):
        return
    alerts = db.get_whisper_alerts_by_twitch_user_id(to_user_id)
    if not alerts:
        return
    for alert in alerts:
        if db.is_bot_blocked(alert.owner_id):
            continue
        if _user_notifications_paused(db, alert.owner_id):
            continue
        lang = db.get_user_locale(alert.owner_id) or DEFAULT_LOCALE
        to_login = str(getattr(event, "to_user_login", "") or "") or alert.twitch_login
        url = whisper_conversation_url(
            to_login=to_login,
            from_login=str(getattr(event, "from_user_login", "") or ""),
        )
        text = format_whisper_alert(lang, event, url=url)
        try:
            await application.bot.send_message(
                alert.owner_id,
                text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Forbidden:
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, alert.owner_id, source="whisper")
        except BadRequest as exc:
            logger.warning(
                "Cannot send whisper alert to %s: %s", alert.owner_id, exc
            )

async def on_whisper_eventsub_revoked(
    application: Application, twitch_user_id: str
) -> None:
    db: Database = application.bot_data["db"]
    owner_ids = db.disable_whisper_alerts_for_twitch_user(twitch_user_id)
    for owner_id in owner_ids:
        if db.is_bot_blocked(owner_id):
            continue
        if _user_notifications_paused(db, owner_id):
            continue
        lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
        try:
            await application.bot.send_message(
                owner_id, t("whisper_alerts_revoked", lang)
            )
        except Forbidden:
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, owner_id, source="whisper_revoke")
        except BadRequest as exc:
            logger.warning("Cannot send whisper revoke notice to %s: %s", owner_id, exc)

async def _refresh_sys_notifications_menu(
    query, context: ContextTypes.DEFAULT_TYPE, lang: str, user_id: int
) -> None:
    db: Database = context.application.bot_data["db"]
    await query.edit_message_text(
        _sys_notifications_menu_text(lang, user_id),
        reply_markup=sys_notifications_keyboard(
            lang,
            updates_enabled=db.get_receive_bot_updates(user_id),
            availability_enabled=db.get_receive_availability_updates(user_id),
            other_enabled=db.get_receive_other_updates(user_id),
            promo_enabled=db.get_receive_promo_updates(user_id),
            sync_enabled=db.get_receive_sync_updates(user_id),
            beta_enabled=db.get_receive_beta_updates(user_id),
        ),
    )

async def on_sys_updates_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_receive_bot_updates(user_id, not db.get_receive_bot_updates(user_id))
    await _refresh_sys_notifications_menu(query, context, lang, user_id)

async def on_sys_availability_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_receive_availability_updates(
        user_id, not db.get_receive_availability_updates(user_id)
    )
    await _refresh_sys_notifications_menu(query, context, lang, user_id)

async def on_sys_other_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_receive_other_updates(user_id, not db.get_receive_other_updates(user_id))
    await _refresh_sys_notifications_menu(query, context, lang, user_id)

async def on_sys_promo_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_receive_promo_updates(user_id, not db.get_receive_promo_updates(user_id))
    await _refresh_sys_notifications_menu(query, context, lang, user_id)

async def on_sys_sync_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_receive_sync_updates(user_id, not db.get_receive_sync_updates(user_id))
    await _refresh_sys_notifications_menu(query, context, lang, user_id)


async def on_sys_beta_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.set_receive_beta_updates(user_id, not db.get_receive_beta_updates(user_id))
    await _refresh_sys_notifications_menu(query, context, lang, user_id)


async def announce_new_beta_features(context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM opted-in users when a beta feature first appears in the manifest."""
    import html as html_lib

    from bot_helpers import _BROADCAST_SEND_PAUSE, _send_dm_html
    from i18n import DEFAULT_LOCALE

    db: Database = context.application.bot_data["db"]
    pending = beta_features.pending_beta_announcements(db)
    if not pending:
        return
    recipients = [
        uid for uid in db.get_beta_update_recipients() if not db.is_bot_blocked(uid)
    ]
    locales = db.get_user_locales(recipients) if recipients else {}
    for feat in pending:
        for uid in recipients:
            lang = locales.get(uid) or DEFAULT_LOCALE
            title = t(feat.title_key, lang)
            desc = t(feat.description_key, lang)
            body = (
                f"{html_lib.escape(t('beta_announce_header', lang))}\n\n"
                f"<b>{html_lib.escape(title)}</b>\n"
                f"{html_lib.escape(desc)}"
            )
            footer = t(
                "broadcast_footer",
                lang,
                type=t("sys_beta_label", lang),
            )
            await _send_dm_html(
                context.bot,
                db,
                uid,
                f"{body}\n\n{footer}",
                reply_markup=dm_main_menu_keyboard(lang),
                disable_web_page_preview=True,
                outbound_kind=f"beta_announce:{feat.id}",
            )
            await asyncio.sleep(_BROADCAST_SEND_PAUSE)
        db.mark_beta_feature_announced(feat.id)
        logger.info(
            "Announced beta feature %s to %s recipients",
            feat.id,
            len(recipients),
        )

