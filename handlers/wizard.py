from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
from datetime import datetime, timezone
from types import SimpleNamespace
from io import BytesIO
from typing import Any

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import ContextTypes, ConversationHandler

import analytics
import demo_mode
import premium as prem
import request_context
from bot_helpers import (
    _menu,
    _settings_inline,
    _settings_kb,
    _user_lang,
    _wizard,
    is_private_chat,
    message_text_for_template,
    reply_chat_id,
    retire_setup_card,
    retire_setup_ui,
)
from db import Database, Subscription
from db.models import (
    CATEGORY_FILTER_MAX,
    CATEGORY_PICK_PAGE_SIZE,
    CATEGORY_SEARCH_LIMIT,
    dump_category_filter,
    parse_category_filter,
)
from handlers.watch import (
    _go_watch_categories_prompt,
    _go_watch_filters_prompt,
    _go_watch_language_prompt,
    _go_watch_tags_prompt,
    _go_watch_viewers_prompt,
)
from i18n import (
    admin_other_audience_keyboard,
    admin_type_keyboard,
    admin_wizard_menu,
    alert_type_keyboard,
    all_btn_texts,
    all_wizard_nav_buttons,
    broadcast_menu_inline,
    category_filter_nav_keyboard,
    category_filter_pick_keyboard,
    channel_dup_keyboard,
    delay_keyboard,
    delete_old_keyboard,
    dest_bind_keyboard,
    dest_keyboard,
    dest_label,
    draft_resume_keyboard,
    dest_streamer_topic_delete_keyboard,
    dest_streamer_topic_icon_keyboard,
    dest_streamer_topic_keyboard,
    advanced_options_keyboard,
    ignore_keywords_keyboard,
    image_cover_prompt,
    image_edit_keyboard,
    image_position_keyboard,
    is_menu_button,
    multistream_keyboard,
    link_preview_keyboard,
    advanced_options_prompt_html,
    placeholders_link_html,
    premium_gate_keyboard,
    repeat_keyboard,
    schedule_live_add_keyboard,
    schedule_reminder_keyboard,
    setup_alert_settings_note,
    edit_updated_keyboard,
    setup_done_keyboard,
    t,
    manual_template_confirm_keyboard,
    template_link_check_keyboard,
    template_strip_keyboard,
    template_typo_keyboard,
    webhook_setup_html,
    wizard_nav_inline,
)
from links import (
    TelegramTopicLink,
    is_telegram_invite_link,
    parse_telegram_invite_link,
    parse_telegram_public_chat_link,
    parse_telegram_topic_link,
)
from twitch import (
    AI_GAME_COVER_IMAGE_ID,
    GAME_COVER_IMAGE_ID,
    STREAM_PREVIEW_IMAGE_ID,
    STREAM_VIDEO_PREVIEW_IMAGE_ID,
    STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID,
    TwitchClient,
    find_placeholder_typos,
    fix_placeholder_typos,
    custom_animation_image_id,
    is_ai_game_cover_image,
    is_dynamic_alert_image,
    is_game_cover_image,
    is_stream_preview_image,
    is_stream_video_preview_image,
    is_stream_file_video_preview_image,
    merge_ignore_keywords,
    normalize_ignore_keywords,
    render_template,
    strip_code_around_links,
    template_has_link,
)

logger = logging.getLogger(__name__)

# One-shot DM after first create-wizard open if a paused draft remains.
WIZARD_DRAFT_REMIND_AFTER_SEC = 24 * 3600


def _wz() -> dict[str, int]:
    from bot import (
        ADMIN_MSG_AUDIENCE,
        ADMIN_MSG_IDS,
        ADMIN_MSG_SCHEDULE,
        ADMIN_MSG_TEXT,
        ADMIN_MSG_TYPE,
        AI_SUB_CONFIRM,
        AI_SUB_PROMPT,
        ALERT_TYPE,
        CHANNEL,
        CHANNEL_DUP,
        DRAFT_RESUME,
        CHAT_BUTTON_ASK,
        CUSTOM_BUTTONS,
        MULTISTREAM,
        DELAY_MINUTES,
        DELAY_SEND,
        DELETE_OLD,
        DEST_CHAT,
        DEST_STREAMER_TOPIC,
        DEST_STREAMER_TOPIC_ICON,
        DEST_TYPE,
        CATEGORY_FILTER,
        EDIT_CATEGORY_FILTER,
        EDIT_IGNORE_KEYWORDS,
        EDIT_TEMPLATE,
        IGNORE_KEYWORDS,
        IMAGE_ASK,
        IMAGE_POSITION,
        IMAGE_UPLOAD,
        LINK_PREVIEW,
        PREMIUM_GATE,
        OVERLAP_OPTIONS,
        REPEAT_ALLOW,
        REPEAT_MUTE_MINUTES,
        REPEATS_MINUTES,
        SCHEDULE_LIVE_ASK,
        SCHEDULE_REMINDER_ASK,
        SCHEDULE_REMINDER_MINUTES,
        SCHEDULE_CANCEL_TEMPLATE,
        TEMPLATE,
        TEMPLATE_LINK,
        MANUAL_TEMPLATE_CONFIRM,
        TEMPLATE_TYPO_CONFIRM,
        TOP_DONATIONS_TEMPLATE,
        COLLAB_TEMPLATE,
        COLLAB_NOTIFY_MODE,
        WATCH_FILTERS,
        WATCH_LANGUAGE,
        WATCH_DELIVERY,
        WATCH_TAGS,
        WATCH_VIEWERS,
        ADVANCED_OPTIONS,
        DELETE_AGE_MINUTES,
        PIN_UNPIN_MINUTES,
    )

    return {
        "ADMIN_MSG_AUDIENCE": ADMIN_MSG_AUDIENCE,
        "ADMIN_MSG_IDS": ADMIN_MSG_IDS,
        "ADMIN_MSG_SCHEDULE": ADMIN_MSG_SCHEDULE,
        "ADMIN_MSG_TEXT": ADMIN_MSG_TEXT,
        "ADMIN_MSG_TYPE": ADMIN_MSG_TYPE,
        "AI_SUB_CONFIRM": AI_SUB_CONFIRM,
        "AI_SUB_PROMPT": AI_SUB_PROMPT,
        "ALERT_TYPE": ALERT_TYPE,
        "CHANNEL": CHANNEL,
        "CHANNEL_DUP": CHANNEL_DUP,
        "DRAFT_RESUME": DRAFT_RESUME,
        "CHAT_BUTTON_ASK": CHAT_BUTTON_ASK,
        "CUSTOM_BUTTONS": CUSTOM_BUTTONS,
        "MULTISTREAM": MULTISTREAM,
        "CATEGORY_FILTER": CATEGORY_FILTER,
        "DELAY_MINUTES": DELAY_MINUTES,
        "DELAY_SEND": DELAY_SEND,
        "DELETE_OLD": DELETE_OLD,
        "DEST_CHAT": DEST_CHAT,
        "DEST_STREAMER_TOPIC": DEST_STREAMER_TOPIC,
        "DEST_STREAMER_TOPIC_ICON": DEST_STREAMER_TOPIC_ICON,
        "DEST_TYPE": DEST_TYPE,
        "EDIT_CATEGORY_FILTER": EDIT_CATEGORY_FILTER,
        "EDIT_IGNORE_KEYWORDS": EDIT_IGNORE_KEYWORDS,
        "EDIT_TEMPLATE": EDIT_TEMPLATE,
        "IGNORE_KEYWORDS": IGNORE_KEYWORDS,
        "ADVANCED_OPTIONS": ADVANCED_OPTIONS,
        "IMAGE_ASK": IMAGE_ASK,
        "IMAGE_POSITION": IMAGE_POSITION,
        "IMAGE_UPLOAD": IMAGE_UPLOAD,
        "LINK_PREVIEW": LINK_PREVIEW,
        "PREMIUM_GATE": PREMIUM_GATE,
        "OVERLAP_OPTIONS": OVERLAP_OPTIONS,
        "REPEAT_ALLOW": REPEAT_ALLOW,
        "REPEAT_MUTE_MINUTES": REPEAT_MUTE_MINUTES,
        "REPEATS_MINUTES": REPEATS_MINUTES,
        "SCHEDULE_LIVE_ASK": SCHEDULE_LIVE_ASK,
        "SCHEDULE_REMINDER_ASK": SCHEDULE_REMINDER_ASK,
        "SCHEDULE_REMINDER_MINUTES": SCHEDULE_REMINDER_MINUTES,
        "SCHEDULE_CANCEL_TEMPLATE": SCHEDULE_CANCEL_TEMPLATE,
        "TEMPLATE": TEMPLATE,
        "TEMPLATE_LINK": TEMPLATE_LINK,
        "MANUAL_TEMPLATE_CONFIRM": MANUAL_TEMPLATE_CONFIRM,
        "TEMPLATE_TYPO_CONFIRM": TEMPLATE_TYPO_CONFIRM,
        "TOP_DONATIONS_TEMPLATE": TOP_DONATIONS_TEMPLATE,
        "COLLAB_TEMPLATE": COLLAB_TEMPLATE,
        "COLLAB_NOTIFY_MODE": COLLAB_NOTIFY_MODE,
        "WATCH_FILTERS": WATCH_FILTERS,
        "WATCH_LANGUAGE": WATCH_LANGUAGE,
        "WATCH_DELIVERY": WATCH_DELIVERY,
        "WATCH_TAGS": WATCH_TAGS,
        "WATCH_VIEWERS": WATCH_VIEWERS,
        "DELETE_AGE_MINUTES": DELETE_AGE_MINUTES,
        "PIN_UNPIN_MINUTES": PIN_UNPIN_MINUTES,
    }


def _subs_for_owner(db: Database, owner_id: int):
    from bot import _subs_for_owner as _impl

    return _impl(db, owner_id)


def _owner_sub_number(db: Database, owner_id: int, sub_id: int) -> int:
    from bot import _owner_sub_number as _impl

    return _impl(db, owner_id, sub_id)


def _ignore_keywords_note(keywords: str, use_global: bool, lang: str) -> str:
    from bot import _ignore_keywords_note as _impl

    return _impl(keywords, use_global, lang)


def _edit_menu_text(*args, **kwargs):
    from bot import _edit_menu_text as _impl

    return _impl(*args, **kwargs)


def _edit_options_for_sub(*args, **kwargs):
    from bot import _edit_options_for_sub as _impl

    return _impl(*args, **kwargs)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from bot import cancel as _impl

    return await _impl(update, context)


async def _save_edit_image(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    from bot import _save_edit_image as _impl

    return await _impl(update, context, lang)


async def _save_edit_template(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str, template: str) -> int:
    from bot import _save_edit_template as _impl

    return await _impl(update, context, lang, template)


async def _prompt_edit_template(
    *, bot, user_id: int, lang: str, sub, sub_num: int, edit_query=None
) -> None:
    from bot import _prompt_edit_template as _impl

    return await _impl(
        bot=bot,
        user_id=user_id,
        lang=lang,
        sub=sub,
        sub_num=sub_num,
        edit_query=edit_query,
    )


def _membership_check_blocked(exc: BadRequest | Forbidden) -> bool:
    msg = str(exc).lower()
    return "member list is inaccessible" in msg or "chat_admin_required" in msg


async def _resolve_from_topic_link(bot, link: TelegramTopicLink) -> tuple[int, int]:
    from bot import _resolve_from_topic_link as _impl

    return await _impl(bot, link)


def _extract_forward_chat(message) -> tuple[int | None, int | None]:
    from bot import _extract_forward_chat as _impl

    return _impl(message)


async def _send_prompt_with_wizard_inline(
    bot,
    chat_id: int,
    text: str,
    lang: str,
    *,
    inline_markup: InlineKeyboardMarkup,
    update: Update | None = None,
    back: bool = True,
    parse_mode: str | None = ParseMode.HTML,
    disable_web_page_preview: bool = False,
) -> None:
    """Send prompt with inline actions (incl. Back/Cancel). No extra carrier message."""
    _ = (lang, back)
    kwargs: dict = {
        "text": text,
        "reply_markup": inline_markup,
    }
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    if disable_web_page_preview:
        kwargs["disable_web_page_preview"] = True
    if update and update.callback_query:
        await bot.send_message(chat_id=chat_id, **kwargs)
        return
    if update and update.effective_message:
        await update.effective_message.reply_text(**kwargs)
        return
    target_chat = update.effective_chat.id if update and update.effective_chat else chat_id
    await bot.send_message(chat_id=target_chat, **kwargs)

def _render_sub_template(
    sub: Subscription,
    username: str,
    game: str = "",
    name: str = "",
    *,
    twitch: TwitchClient | None = None,
    stream: dict | None = None,
    extra: dict[str, str] | None = None,
    lang: str | None = None,
) -> str:
    import multistream as ms
    from i18n import DEFAULT_LOCALE
    from twitch import template_uses_html

    locale = lang
    if locale is None and twitch is not None:
        db = getattr(twitch, "_igdb_db", None)
        if db is not None:
            try:
                locale = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
            except Exception:
                locale = DEFAULT_LOCALE
    template = sub.message_template or ""
    from handlers.manual_alerts import active_manual_template

    manual = active_manual_template(
        sub, str((stream or {}).get("id") or "")
    )
    if manual:
        template = manual
    if bool(getattr(sub, "notify_on_end", False)) and bool(
        getattr(sub, "end_stream_stats", False)
    ):
        from end_stream_stats import with_end_stream_stats

        template = with_end_stream_stats(
            template,
            locale or DEFAULT_LOCALE,
            getattr(sub, "stream_platform", None),
        )
    merged = dict(extra or {})
    import stream_platforms as sp

    if sp.is_external_subscription(
        stream_platform=getattr(sub, "stream_platform", None),
        twitch_user_id=getattr(sub, "twitch_user_id", None),
    ):
        # Prefer the current broadcast URL over the saved channel page.
        ext_url = str((stream or {}).get("url") or "").strip()
        if not ext_url:
            ext_url = str(getattr(sub, "stream_url", "") or "").strip()
        if ext_url:
            merged.setdefault("url", ext_url)
        ch = sp.channel_from_subscription(
            stream_platform=str(getattr(sub, "stream_platform", "") or ""),
            twitch_username=str(getattr(sub, "twitch_username", "") or ""),
            twitch_user_id=str(getattr(sub, "twitch_user_id", "") or ""),
            stream_url=str(getattr(sub, "stream_url", "") or ""),
        )
        card: dict[str, str] = {}
        if ch is not None and ch.platform in ("youtube", "tiktok"):
            try:
                card = sp.external_channel_card(ch)
            except Exception:
                card = {}
        display = str(card.get("display_name") or "").strip()
        if display:
            merged.setdefault("display_name", display)
            username = display
        elif username:
            merged.setdefault("display_name", username)
        followers = str(card.get("followers") or "").strip()
        if followers:
            merged.setdefault("followers", followers)
    if any(f"{{{key}}}" in template for key in ms.MULTISTREAM_PLACEHOLDERS):
        for key, val in ms.multistream_placeholders(
            getattr(sub, "multistream_channels", None), template
        ).items():
            merged.setdefault(key, val)
    import rgg_land as rgg

    if rgg.template_has_rgg_placeholder(template):
        stream_title = name or str((stream or {}).get("title") or "")
        # Only scrape/fill when the live title marks the stream as RGG.
        if rgg.stream_title_mentions_rgg(stream_title):
            try:
                for key, val in rgg.placeholder_values(
                    username, template=template
                ).items():
                    merged.setdefault(key, val)
            except Exception:
                for key, val in rgg.empty_placeholders(login=username).items():
                    merged.setdefault(key, val)
        else:
            # No RGG/РГГ in title — send as if {rgg_*} were not in the template.
            template = rgg.strip_rgg_placeholders(template)
    return render_template(
        template,
        username,
        game,
        name,
        stream=stream,
        extra=merged,
        strip_name_mentions=bool(sub.strip_name_mentions),
        twitch=twitch,
        escape_html=template_uses_html(template),
        lang=locale or DEFAULT_LOCALE,
    )

async def _prompt_repeat_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str, *, edit: bool = False
) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not await prem.advanced_mode_on(context.bot, db, user_id, channel=_wizard_channel(context)):
        context.user_data["suppress_repeat_minutes"] = 0
        return await _go_after_repeat(update, context, lang)
    if (
        not edit
        and context.user_data.get("advanced_options_done")
        and not context.user_data.get("adv_want_repeat")
    ):
        context.user_data["suppress_repeat_minutes"] = 0
        return await _go_after_repeat(update, context, lang)
    if not await prem.has_feature(
        context.bot, db, user_id, "repeat", channel=_wizard_channel(context)
    ):
        return await _show_premium_gate(
            update, context, feature="repeat", first_step=False
        )
    # Extras checkbox = mute repeats — ask minutes, skip Yes/No.
    if (
        not edit
        and context.user_data.get("advanced_options_done")
        and context.user_data.get("adv_want_repeat")
    ):
        await context.bot.send_message(
            reply_chat_id(update),
            t("repeat_mute_prompt", lang),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["REPEAT_MUTE_MINUTES"])
        return _wz()["REPEAT_MUTE_MINUTES"]
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                t("repeat_prompt", lang),
                reply_markup=repeat_keyboard(lang),
            )
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update),
                t("repeat_prompt", lang),
                reply_markup=repeat_keyboard(lang),
            )
    else:
        await update.effective_message.reply_text(
            t("repeat_prompt", lang),
            reply_markup=repeat_keyboard(lang),
        )
    _set_wizard_back(context, _wz()["REPEAT_ALLOW"])
    return _wz()["REPEAT_ALLOW"]

async def _show_premium_gate(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    feature: str,
    first_step: bool,
) -> int:
    from premium_handlers import remember_premium_attribution

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    context.user_data["premium_gate_feature"] = feature
    context.user_data["premium_gate_first"] = first_step
    remember_premium_attribution(
        context, user_id, source="premium_gate", feature=str(feature or "")
    )
    analytics.capture(
        user_id,
        "premium_gate_shown",
        {"feature": str(feature or ""), "first_step": bool(first_step)},
    )
    action = t(
        "premium_gate_action_cancel" if first_step else "premium_gate_action_skip",
        lang,
    )
    text = _premium_gate_text(lang, feature, action)
    buy_fid = prem.intent_feature_to_purchasable(str(feature or ""))
    buy_stars = prem.stars_feature_price(user_id) if buy_fid else None
    markup = premium_gate_keyboard(
        lang,
        first_step=first_step,
        buy_feature_id=buy_fid,
        buy_stars=buy_stars,
    )
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update), text, reply_markup=markup
            )
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)
    return _wz()["PREMIUM_GATE"]

_GATE_FEATURE_LABEL = {
    "alert_type": "premium_feat_alert_types",
    "alert_types": "premium_feat_alert_types",
    "sync": "premium_feat_twitch_sync",
    "ignore_keywords": "premium_feat_ignore_keywords",
    "category_filter": "premium_feat_category_filter",
    "delay": "premium_feat_delay",
    "repeat": "premium_feat_repeat",
    "delete_old": "premium_feat_delete_prev",
}

def _premium_gate_text(lang: str, feature: str, action: str) -> str:
    if feature == "active_limit":
        return t("premium_active_limit", lang, limit=prem.free_active_limit())
    label_key = _GATE_FEATURE_LABEL.get(feature)
    if label_key:
        reason = t(label_key, lang, free_limit=prem.free_active_limit())
        return t("premium_gate_feature", lang, feature=reason, action=action)
    return t("premium_gate", lang, action=action)

async def on_premium_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from premium_handlers import (
        open_premium_intent_screen,
        remember_premium_attribution,
        start_feature_invoice,
    )

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    action = query.data.split(":", 1)[1]
    feature = context.user_data.get("premium_gate_feature", "")
    first = bool(context.user_data.get("premium_gate_first"))
    db: Database = context.application.bot_data["db"]

    if action == "buy_feat":
        fid = prem.intent_feature_to_purchasable(str(feature or ""))
        analytics.capture(
            user_id,
            "premium_gate_buy_feat",
            {"feature": str(feature or ""), "intent": fid or "", "first_step": bool(first)},
        )
        if not fid:
            await retire_setup_card(context.bot, query, context)
            await open_premium_intent_screen(
                context.bot,
                user_id,
                lang,
                db,
                update=update,
                context=context,
                source="premium_gate",
                feature=str(feature or ""),
            )
        else:
            remember_premium_attribution(
                context, user_id, source="premium_gate", feature=str(feature or "")
            )
            await start_feature_invoice(
                query,
                context,
                user_id=user_id,
                lang=lang,
                feature_ids=[fid],
            )
        await context.bot.send_message(
            reply_chat_id(update),
            t("menu_settings", lang),
            reply_markup=_settings_inline(lang, db, user_id),
        )
        context.user_data.clear()
        return ConversationHandler.END

    if action == "get":
        analytics.capture(
            user_id,
            "premium_gate_get",
            {"feature": str(feature or ""), "first_step": bool(first)},
        )
        await retire_setup_card(context.bot, query, context)
        await open_premium_intent_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="premium_gate",
            feature=str(feature or ""),
        )
        await context.bot.send_message(
            reply_chat_id(update),
            t("menu_settings", lang),
            reply_markup=_settings_inline(lang, db, user_id),
        )
        context.user_data.clear()
        return ConversationHandler.END

    if action == "cancel" or (first and action == "skip"):
        await retire_setup_card(context.bot, query, context)
        return await cancel(update, context)

    await retire_setup_card(context.bot, query, context)
    if feature == "ignore_keywords":
        context.user_data["ignore_keywords"] = ""
        context.user_data["use_global_ignore"] = False
        return await _go_after_ignore_keywords(update, context, lang)
    if feature == "category_filter":
        context.user_data["category_filter"] = ""
        context.user_data["category_filter_list"] = []
        context.user_data["adv_want_categories"] = False
        return await _go_ignore_keywords_prompt(update, context, lang)
    if feature == "delay":
        context.user_data["delay_minutes"] = 0
        return await _continue_after_delay(update, context, lang)
    if feature == "repeat":
        context.user_data["suppress_repeat_minutes"] = 0
        return await _go_after_repeat(update, context, lang)
    if feature == "delete_old":
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["delete_other_alerts"] = False
        chat_id = context.user_data.get("pending_chat_id", user_id)
        thread_id = context.user_data.get("pending_thread_id")
        return await _finish_subscription(update, context, user_id, chat_id, thread_id)
    return await cancel(update, context)

async def _continue_after_delay(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After delay step: skip repeat mute for upcoming / stream-end / category-change."""
    context.user_data.setdefault("suppress_repeat_minutes", 0)
    if context.user_data.get("alert_type") in ("upcoming", "end", "category"):
        return await _go_after_repeat(update, context, lang)
    return await _prompt_repeat_step(update, context, lang)

async def _prompt_schedule_reminder_ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    text = t("schedule_reminder_prompt", lang)
    markup = schedule_reminder_keyboard(lang)
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update), text, reply_markup=markup
            )
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)
    context.user_data["schedule_reminder_offered"] = True
    _set_wizard_back(context, _wz()["SCHEDULE_REMINDER_ASK"])
    return _wz()["SCHEDULE_REMINDER_ASK"]

def _wizard_dest_ready(data: dict) -> bool:
    """True when wizard user_data already has a completable destination."""
    dest = str(data.get("dest_type") or "").strip().lower()
    if dest == "dm":
        return True
    if dest in ("chat", "channel", "group"):
        return int(data.get("pending_chat_id") or data.get("dest_chat_id") or 0) != 0
    if dest == "discord":
        return bool(str(data.get("discord_webhook") or "").strip())
    if dest == "webhook":
        return bool(str(data.get("webhook_url") or "").strip())
    if dest == "max":
        return int(data.get("pending_chat_id") or 0) != 0
    if dest == "vk":
        return int(data.get("pending_chat_id") or 0) != 0 and bool(
            str(data.get("webhook_secret") or "").strip()
        )
    return False


_DEST_UNSUPPORTED_LABEL_KEY = {
    "image": "advanced_options_image",
    "buttons": "advanced_options_buttons",
    "live_remind": "advanced_options_live_remind",
    "collab": "advanced_options_collab",
    "alert_type": "dest_unsupported_alert_type",
    "pin": "advanced_options_pin",
    "delete_previous": "advanced_options_delete",
    "silent": "advanced_options_silent",
    "preview": "dest_unsupported_link_preview",
    "streamer_topic": "advanced_options_streamer_topic",
}


def _dest_unsupported_option_ids(data: dict, dest_type: str) -> list[str]:
    """Enabled wizard options the chosen destination cannot deliver."""
    dest = str(dest_type or "").strip().lower()
    if dest == "chat":
        dest = "channel"
    if dest not in ("dm", "channel", "group", "discord", "max", "vk", "webhook"):
        return []
    telegram = dest in ("dm", "channel", "group")
    ids: list[str] = []
    if dest == "vk":
        # VK wall autoposting is text-only, live alerts, no buttons/images.
        if data.get("image_file_id"):
            ids.append("image")
        if data.get("custom_buttons_list"):
            ids.append("buttons")
        if data.get("attach_live_remind_button") or data.get(
            "adv_want_live_remind"
        ):
            ids.append("live_remind")
        if (
            data.get("notify_on_collab")
            or data.get("adv_want_collab")
            or data.get("collab_message_template")
        ):
            ids.append("collab")
        if str(data.get("alert_type") or "") not in ("", "live"):
            ids.append("alert_type")
    if (data.get("pin_message") or data.get("adv_want_pin")) and dest not in (
        "channel",
        "group",
    ):
        ids.append("pin")
    if (data.get("delete_previous") or data.get("adv_want_delete")) and dest not in (
        "channel",
        "group",
        "discord",
    ):
        ids.append("delete_previous")
    if (data.get("disable_notification") or data.get("adv_want_silent")) and not telegram:
        ids.append("silent")
    if data.get("disable_link_preview") and not telegram:
        ids.append("preview")
    if (
        data.get("streamer_topic_enabled") or data.get("adv_want_streamer_topic")
    ) and dest != "dm":
        ids.append("streamer_topic")
    return ids


def _dest_unsupported_notice(data: dict, dest_type: str, lang: str) -> str:
    ids = _dest_unsupported_option_ids(data, dest_type)
    if not ids:
        return ""
    items = "\n".join(
        f"• {t(_DEST_UNSUPPORTED_LABEL_KEY[i], lang)}" for i in ids
    )
    return "\n\n" + t("dest_unsupported_options", lang, items=items)


async def _wizard_dest_early_variant(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> str | None:
    """Cache PostHog wizard-dest-early-skip variant for this wizard session."""
    key = "wizard_dest_early_variant"
    if key not in context.user_data:
        db: Database = context.application.bot_data["db"]
        # Blocking HTTPS — keep it off the event loop (same as topics flag).
        variant = await asyncio.to_thread(
            analytics.wizard_dest_early_variant, user_id, db
        )
        context.user_data[key] = variant
    raw = context.user_data.get(key)
    return raw if isinstance(raw, str) else None


async def _wizard_skip_early_dest(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> bool:
    return await _wizard_dest_early_variant(context, user_id) == "test"


async def _wizard_skip_final_dest(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> bool:
    return await _wizard_dest_early_variant(context, user_id) == "early_only"


async def _prompt_dest_step(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    edit: bool = False,
    phase: str | None = None,
) -> int:
    # Destination edits must keep the picker; early_only must not skip it.
    if context.user_data.get("wizard_edit") and context.user_data.get("edit_sub_id"):
        edit = True
    if phase is None:
        # Early picker only before the template step. Manual template leaves
        # message_template empty, so it must not re-open the early phase.
        early_phase = (
            context.user_data.get("dest_phase") == "early"
            and not context.user_data.get("message_template")
            and not context.user_data.get("manual_template")
            and not context.user_data.get("advanced_options_done")
        )
        phase = "early" if early_phase else "final"
    context.user_data["dest_phase"] = phase
    early = phase == "early"
    # early_only: when destination was chosen early, skip the final picker and
    # finish (same path as dest:continue).
    if (
        not early
        and not edit
        and _wizard_dest_ready(context.user_data)
        and await _wizard_skip_final_dest(context, update.effective_user.id)
    ):
        chat_id = int(
            context.user_data.get("pending_chat_id")
            or context.user_data.get("dest_chat_id")
            or update.effective_user.id
        )
        context.user_data["pending_chat_id"] = chat_id
        if context.user_data.get("dest_type") == "dm":
            return await _continue_after_dm_dest(update, context, lang)
        return await _prompt_delete_old(update, context, lang)
    show_continue = (not early) and _wizard_dest_ready(context.user_data)
    # early_only has no final dest step — early choice is mandatory (no Skip).
    allow_skip = True
    if early:
        allow_skip = not await _wizard_skip_final_dest(
            context, update.effective_user.id
        )
    if early:
        prompt_key = (
            "dest_prompt_early" if allow_skip else "dest_prompt_early_required"
        )
    else:
        prompt_key = "dest_prompt_final"
    prompt_text = t(prompt_key, lang)
    if early:
        prompt_text = _with_alert_type_intro(context.user_data, lang, prompt_text)
    else:
        prompt_text += _dest_unsupported_notice(
            context.user_data, context.user_data.get("dest_type"), lang
        )
    markup = dest_keyboard(
        lang,
        early=early,
        show_continue=show_continue,
        allow_skip=allow_skip,
        allow_vk=str(context.user_data.get("alert_type") or "") in ("", "live"),
    )
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                prompt_text,
                reply_markup=markup,
            )
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update),
                prompt_text,
                reply_markup=markup,
            )
    else:
        await update.effective_message.reply_text(
            prompt_text,
            reply_markup=markup,
        )
    _set_wizard_back(context, _wz()["DEST_TYPE"])
    return _wz()["DEST_TYPE"]

async def _go_before_dest_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    context.user_data["attach_chat_button"] = False
    if not await prem.advanced_mode_on(context.bot, db, user_id, channel=_wizard_channel(context)):
        context.user_data.setdefault("attach_live_remind_button", False)
        return await _prompt_dest_step(update, context, lang)
    if context.user_data.get("advanced_options_done"):
        if context.user_data.get("alert_type") == "upcoming":
            context.user_data["attach_live_remind_button"] = bool(
                context.user_data.get("adv_want_live_remind")
            )
        else:
            context.user_data["attach_live_remind_button"] = False
        return await _go_custom_buttons_step(update, context, lang)
    return await _go_custom_buttons_step(update, context, lang)


async def _go_custom_buttons_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """Optional custom-buttons manager before destination (after Extras)."""
    from handlers.custom_buttons_ui import (
        maybe_entitled_custom_buttons,
        show_custom_buttons_screen,
        _set_ud_buttons,
    )
    import custom_buttons as cbtn

    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    want = bool(context.user_data.get("adv_want_buttons"))
    entitled = await maybe_entitled_custom_buttons(
        context.bot, db, user_id, channel=_wizard_channel(context)
    )
    if not want or not entitled:
        context.user_data.setdefault("custom_buttons", "[]")
        context.user_data.setdefault("custom_buttons_list", [])
        return await _go_multistream_step(update, context, lang)

    if "custom_buttons_list" not in context.user_data:
        _set_ud_buttons(
            context, cbtn.parse_custom_buttons(context.user_data.get("custom_buttons"))
        )
    context.user_data.pop("cbtn_awaiting", None)
    context.user_data.pop("cbtn_edit_index", None)
    _set_wizard_back(context, _wz()["CUSTOM_BUTTONS"])
    return await show_custom_buttons_screen(
        update,
        context,
        lang,
        state=_wz()["CUSTOM_BUTTONS"],
        show_skip=True,
        show_back=True,
    )


async def receive_wizard_custom_buttons_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.custom_buttons_ui import receive_custom_buttons_callback

    async def _done(upd, ctx, lang):
        return await _go_multistream_step(upd, ctx, lang)

    async def _back(upd, ctx, lang):
        return await _wizard_back_before_dest(upd, ctx, lang)

    return await receive_custom_buttons_callback(
        update,
        context,
        state=_wz()["CUSTOM_BUTTONS"],
        on_done=_done,
        on_back=_back,
        on_cancel=cancel,
        show_skip=True,
    )


async def receive_wizard_custom_buttons_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.custom_buttons_ui import receive_custom_buttons_text
    from i18n import all_btn_texts, all_wizard_nav_buttons

    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if text in all_btn_texts("wizard_cancel"):
        return await cancel(update, context)
    if text in all_btn_texts("wizard_back") or text in all_wizard_nav_buttons():
        if text in all_btn_texts("wizard_back"):
            if context.user_data.get("cbtn_awaiting"):
                context.user_data.pop("cbtn_awaiting", None)
                context.user_data.pop("cbtn_edit_index", None)
                from handlers.custom_buttons_ui import show_custom_buttons_screen

                return await show_custom_buttons_screen(
                    update,
                    context,
                    lang,
                    state=_wz()["CUSTOM_BUTTONS"],
                    show_skip=True,
                )
            return await _wizard_back_before_dest(update, context, lang)
    return await receive_custom_buttons_text(
        update,
        context,
        state=_wz()["CUSTOM_BUTTONS"],
        show_skip=True,
    )


def _multistream_prompt_text(context: ContextTypes.DEFAULT_TYPE, lang: str) -> str:
    import multistream as ms

    channels = context.user_data.get("multistream_list")
    if channels is None:
        channels = ms.parse_multistream_channels(
            context.user_data.get("multistream_channels")
        )
        context.user_data["multistream_list"] = channels
    if not channels:
        return t("multistream_prompt_empty", lang, max=ms.MULTISTREAM_MAX)
    lines = []
    for ch in channels:
        lines.append(
            t(
                "multistream_list_item",
                lang,
                platform=t(f"platform_{ch.platform}", lang),
                label=ch.label or ch.channel_id,
            )
        )
    return t(
        "multistream_prompt",
        lang,
        max=ms.MULTISTREAM_MAX,
        list="\n".join(lines),
    )


async def _go_multistream_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """Optional multistream channel list before destination (live + Extras only)."""
    import multistream as ms

    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    want = bool(context.user_data.get("adv_want_multistream"))
    alert = context.user_data.get("alert_type")
    entitled = await prem.has_feature(
        context.bot,
        db,
        user_id,
        ms.FEATURE_ID,
        channel=_wizard_channel(context),
    )
    if alert != "live" or not want or not entitled:
        context.user_data.setdefault("multistream_channels", "[]")
        context.user_data.setdefault("multistream_list", [])
        return await _prompt_dest_step(update, context, lang)

    if "multistream_list" not in context.user_data:
        context.user_data["multistream_list"] = ms.parse_multistream_channels(
            context.user_data.get("multistream_channels")
        )
    channels = context.user_data["multistream_list"]
    text = _multistream_prompt_text(context, lang)
    markup = multistream_keyboard(
        lang, has_channels=bool(channels), show_skip=True, show_back=True
    )
    chat_id = reply_chat_id(update)
    if update.callback_query:
        await context.bot.send_message(
            chat_id, text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    else:
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    _set_wizard_back(context, _wz()["MULTISTREAM"])
    return _wz()["MULTISTREAM"]


async def receive_wizard_multistream_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import multistream as ms

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    action = (query.data or "").split(":")[-1]
    if action == "back":
        await query.answer()
        if context.user_data.get("adv_want_buttons"):
            return await _go_custom_buttons_step(update, context, lang)
        return await _wizard_back_before_dest(update, context, lang)
    if action == "skip":
        context.user_data["multistream_channels"] = "[]"
        context.user_data["multistream_list"] = []
        context.user_data["adv_want_multistream"] = False
        await retire_setup_card(context.bot, query, context)
        return await _prompt_dest_step(update, context, lang)
    if action == "clear":
        context.user_data["multistream_channels"] = "[]"
        context.user_data["multistream_list"] = []
        await query.edit_message_text(t("multistream_cleared", lang))
        return await _go_multistream_step(update, context, lang)
    if action == "done":
        channels = context.user_data.get("multistream_list") or []
        context.user_data["multistream_channels"] = ms.dump_multistream_channels(
            channels
        )
        if not channels:
            context.user_data["adv_want_multistream"] = False
        await retire_setup_card(context.bot, query, context)
        return await _prompt_dest_step(update, context, lang)
    return _wz()["MULTISTREAM"]


async def receive_wizard_multistream_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import multistream as ms
    from config import YOUTUBE_API_KEY

    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if text in all_btn_texts("wizard_cancel"):
        return await cancel(update, context)
    if text in all_btn_texts("wizard_back") or text in all_wizard_nav_buttons():
        if text in all_btn_texts("wizard_back"):
            return await _wizard_back_before_dest(update, context, lang)
    existing = list(context.user_data.get("multistream_list") or [])
    if len(existing) >= ms.MULTISTREAM_MAX:
        await update.effective_message.reply_text(
            t("multistream_full", lang, max=ms.MULTISTREAM_MAX)
        )
        return _wz()["MULTISTREAM"]
    added, errors = ms.parse_multistream_lines(text)
    if any(ms.error_line_looks_like_youtube(e) for e in errors) and not (
        YOUTUBE_API_KEY or ""
    ).strip():
        await update.effective_message.reply_text(t("multistream_youtube_no_key", lang))
    if errors and not added:
        await update.effective_message.reply_text(
            t(
                "multistream_invalid",
                lang,
                lines="\n".join(f"• {html.escape(e)}" for e in errors[:5]),
            ),
            parse_mode=ParseMode.HTML,
        )
        return _wz()["MULTISTREAM"]
    seen = {(c.platform, c.channel_id.lower()) for c in existing}
    for ch in added:
        key = (ch.platform, ch.channel_id.lower())
        if key in seen:
            continue
        existing.append(ch)
        seen.add(key)
        if len(existing) >= ms.MULTISTREAM_MAX:
            break
    context.user_data["multistream_list"] = existing
    context.user_data["multistream_channels"] = ms.dump_multistream_channels(existing)
    if errors:
        await update.effective_message.reply_text(
            t(
                "multistream_invalid",
                lang,
                lines="\n".join(f"• {html.escape(e)}" for e in errors[:5]),
            ),
            parse_mode=ParseMode.HTML,
        )
    await update.effective_message.reply_text(
        _multistream_prompt_text(context, lang),
        reply_markup=multistream_keyboard(
            lang, has_channels=bool(existing), show_skip=True, show_back=True
        ),
        parse_mode=ParseMode.HTML,
    )
    return _wz()["MULTISTREAM"]


async def _wizard_back_before_dest(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    if context.user_data.get("alert_type") == "upcoming":
        return await _go_schedule_reminder_minutes(update, context, lang)
    if context.user_data.get("alert_type") in ("end", "category"):
        after = context.user_data.get("after_delay_state", _wz()["DELAY_SEND"])
        if after == _wz()["DELAY_MINUTES"]:
            return await _go_delay_minutes_prompt(update, context, lang)
        return await _go_delay_prompt(update, context, lang)
    if context.user_data.get("schedule_reminder_offered"):
        if int(context.user_data.get("schedule_reminder_minutes", 0)) > 0:
            return await _go_schedule_reminder_minutes(update, context, lang)
        return await _go_schedule_reminder_ask(update, context, lang)
    return await _go_repeat_prompt(update, context, lang)

async def _go_channel_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    has_alert_type = bool(context.user_data.get("alert_type"))
    prompt_text = _with_alert_type_intro(
        context.user_data, lang, t("new_sub_prompt", lang)
    )
    pending_team = context.user_data.pop("pending_twitch_team", None)
    pending = context.user_data.pop("pending_twitch_channel", None)
    if pending_team or pending:
        label = f"team/{pending_team}" if pending_team else pending
        context.user_data["_channel_text_override"] = (
            f"https://twitch.tv/team/{pending_team}"
            if pending_team
            else f"https://twitch.tv/{pending}"
        )
        _set_wizard_back(context, _wz()["CHANNEL"])
        # Lasting Reply Cancel/Back — pulse+delete drops it before Extras (inline-only).
        send = (
            context.bot.send_message
            if update.callback_query
            else None
        )
        if send is not None:
            await send(
                reply_chat_id(update),
                t("twitch_link_using_channel", lang, username=label),
                reply_markup=_wizard(lang, back=has_alert_type),
            )
        else:
            await update.effective_message.reply_text(
                t("twitch_link_using_channel", lang, username=label),
                reply_markup=_wizard(lang, back=has_alert_type),
            )
        state = await receive_channel(update, context)
        if state == _wz()["CHANNEL"]:
            if update.callback_query:
                await context.bot.send_message(
                    reply_chat_id(update),
                    prompt_text,
                    reply_markup=_wizard(lang, back=has_alert_type),
                )
            else:
                await update.effective_message.reply_text(
                    prompt_text,
                    reply_markup=_wizard(lang, back=has_alert_type),
                )
        return state
    if update.callback_query:
        await context.bot.send_message(
            reply_chat_id(update),
            prompt_text,
            reply_markup=_wizard(lang, back=has_alert_type),
        )
    else:
        await update.effective_message.reply_text(
            prompt_text,
            reply_markup=_wizard(lang, back=has_alert_type),
        )
    _set_wizard_back(context, _wz()["CHANNEL"])
    return _wz()["CHANNEL"]

async def _go_alert_type_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    import beta as beta_features
    from handlers.drops import DROPS_BETA_ID
    from handlers.giveaways import GIVEAWAYS_BETA_ID

    chat_id = reply_chat_id(update)
    user_id = update.effective_user.id
    db: Database = context.application.bot_data["db"]
    show_drops = beta_features.is_enabled(db, user_id, DROPS_BETA_ID)
    show_giveaways = beta_features.is_enabled(db, user_id, GIVEAWAYS_BETA_ID)
    text = t("alert_type_prompt", lang)
    markup = alert_type_keyboard(
        lang,
        show_drops=show_drops,
        show_giveaways=show_giveaways,
    )
    parse_mode = ParseMode.HTML if "<b>" in text else None
    if update.callback_query:
        await context.bot.send_message(
            chat_id, text, reply_markup=markup, parse_mode=parse_mode
        )
    else:
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=parse_mode
        )
    _set_wizard_back(context, _wz()["ALERT_TYPE"])
    return _wz()["ALERT_TYPE"]


async def alert_type_open_other(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """§2.1 → inline Other features (same items as §1.4); stay in ALERT_TYPE."""
    from i18n import new_sub_other_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    text = t("new_sub_other_prompt", lang)
    markup = new_sub_other_keyboard(
        lang, user_id=query.from_user.id, db=db
    )
    parse_mode = ParseMode.HTML if "<b>" in text else None
    await query.edit_message_text(text, reply_markup=markup, parse_mode=parse_mode)
    return _wz()["ALERT_TYPE"]


async def receive_new_sub_other(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Handle Other submenu from New subscription: Back or open a feature."""
    import beta as beta_features
    from handlers.drops import DROPS_BETA_ID
    from handlers.channel_stats import start_channel_stats
    from handlers.follow_monitor import open_follow_monitor_menu
    from handlers.ai_clips import start_ai_clips
    from handlers.game_info import start_game_info
    from handlers.settings import open_stream_chat, open_whisper_alerts_menu
    from handlers.vod_proxy import start_vod_proxy
    from handlers.stream_schedule import start_stream_schedule
    from handlers.watch import start_watch_lucky
    from i18n import new_sub_other_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    action = (query.data or "").split(":", 1)[-1]
    if action == "back":
        db: Database = context.application.bot_data["db"]
        from handlers.giveaways import GIVEAWAYS_BETA_ID

        show_drops = beta_features.is_enabled(db, query.from_user.id, DROPS_BETA_ID)
        show_giveaways = beta_features.is_enabled(
            db, query.from_user.id, GIVEAWAYS_BETA_ID
        )
        text = t("alert_type_prompt", lang)
        markup = alert_type_keyboard(
            lang,
            show_drops=show_drops,
            show_giveaways=show_giveaways,
        )
        parse_mode = ParseMode.HTML if "<b>" in text else None
        await query.edit_message_text(text, reply_markup=markup, parse_mode=parse_mode)
        return _wz()["ALERT_TYPE"]
    if action not in (
        "follow_monitor",
        "ai_clips",
        "whisper_alerts",
        "create_schedule",
        "watch",
        "chat",
        "game_info",
        "channel_stats",
        "vod_proxy",
        "audio_watch",
    ):
        db_kb: Database = context.application.bot_data["db"]
        markup = new_sub_other_keyboard(
            lang, user_id=query.from_user.id, db=db_kb
        )
        await query.edit_message_reply_markup(reply_markup=markup)
        return _wz()["ALERT_TYPE"]
    await retire_setup_card(context.bot, query, context)
    context.user_data.clear()
    if action == "follow_monitor":
        await open_follow_monitor_menu(update, context)
        return ConversationHandler.END
    if action == "ai_clips":
        await start_ai_clips(update, context)
        return ConversationHandler.END
    if action == "whisper_alerts":
        await open_whisper_alerts_menu(update, context)
        return ConversationHandler.END
    if action == "chat":
        await open_stream_chat(update, context)
        return ConversationHandler.END
    if action == "watch":
        return await start_watch_lucky(update, context)
    if action == "game_info":
        return await start_game_info(update, context)
    if action == "channel_stats":
        await start_channel_stats(update, context)
        return ConversationHandler.END
    if action == "vod_proxy":
        return await start_vod_proxy(update, context)
    if action == "audio_watch":
        from handlers.audio_watch import open_audio_watch

        await open_audio_watch(update, context)
        return ConversationHandler.END
    return await start_stream_schedule(update, context)

def _manual_template_on(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(context.user_data.get("manual_template"))


def _end_stream_stats_available(context: ContextTypes.DEFAULT_TYPE) -> bool:
    if context.user_data.get("editing_defaults"):
        return False
    return context.user_data.get("alert_type") == "end" or bool(
        context.user_data.get("notify_on_end")
    )


def _end_stream_stats_on(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(context.user_data.get("end_stream_stats"))


def _template_step_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    show_back: bool,
    editing: bool = False,
    strip_enabled: bool | None = None,
):
    manual = _manual_template_on(context)
    kwargs = {
        "show_strip": strip_enabled is not None,
        "show_back": show_back,
        "show_cancel": True,
        "manual": manual,
        "show_stats": _end_stream_stats_available(context),
        "stats": _end_stream_stats_on(context),
    }
    if strip_enabled is not None:
        kwargs["enabled"] = strip_enabled
    _ = editing
    return template_strip_keyboard(lang, **kwargs)


def _apply_end_stream_stats_to_template(
    context: ContextTypes.DEFAULT_TYPE, lang: str, template: str
) -> str:
    if not _end_stream_stats_available(context):
        return template
    from end_stream_stats import with_end_stream_stats

    return with_end_stream_stats(
        template,
        lang,
        str(context.user_data.get("stream_platform") or "twitch"),
        enabled=_end_stream_stats_on(context),
    )


def _persist_manual_template(
    context: ContextTypes.DEFAULT_TYPE, owner_id: int, enabled: bool
) -> None:
    from stream_alert_defaults import is_edit_flow, update_defaults_draft

    if not is_edit_flow(context.user_data):
        return
    if context.user_data.get("editing_defaults"):
        update_defaults_draft(context.user_data, manual_template=enabled)
        return
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        return
    db: Database = context.application.bot_data["db"]
    db.update_subscription(int(sub_id), owner_id, manual_template=enabled)


async def _go_manual_template_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    await _send_prompt_with_wizard_inline(
        context.bot,
        reply_chat_id(update),
        t("manual_template_confirm", lang),
        lang,
        inline_markup=manual_template_confirm_keyboard(lang),
        update=update,
        disable_web_page_preview=True,
    )
    _set_wizard_back(context, _wz()["MANUAL_TEMPLATE_CONFIRM"])
    return _wz()["MANUAL_TEMPLATE_CONFIRM"]


async def _reshow_edit_template_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str, query=None
) -> int:
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import draft_as_subscription, ensure_defaults_draft

        draft = ensure_defaults_draft(context.user_data, db, owner_id)
        sub = draft_as_subscription(draft, owner_id=owner_id)
        sub_num = 0
    else:
        sub_id = context.user_data.get("edit_sub_id")
        if not sub_id:
            return ConversationHandler.END
        sub = db.get_subscription(int(sub_id), owner_id)
        if not sub:
            await context.bot.send_message(
                reply_chat_id(update), t("sub_not_found", lang)
            )
            return ConversationHandler.END
        sub_num = _owner_sub_number(db, owner_id, int(sub_id))
    await _prompt_edit_template(
        bot=context.bot,
        user_id=owner_id,
        lang=lang,
        sub=sub,
        sub_num=sub_num,
        edit_query=query,
    )
    _set_wizard_back(context, _wz()["EDIT_TEMPLATE"])
    return _wz()["EDIT_TEMPLATE"]


async def _abort_manual_template_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    from stream_alert_defaults import is_edit_flow

    context.user_data["manual_template"] = False
    context.user_data.pop("pending_manual_edit_template", None)
    _persist_manual_template(context, update.effective_user.id, False)
    if is_edit_flow(context.user_data):
        return await _reshow_edit_template_prompt(update, context, lang)
    return await _go_template_prompt(update, context, lang)


def _wizard_has_template(data: dict) -> bool:
    """True when a template is set or the owner writes it per alert (manual)."""
    return bool(data.get("message_template")) or bool(data.get("manual_template"))


async def _go_template_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    display = (
        context.user_data.get("twitch_display_name")
        or context.user_data.get("twitch_username", "")
    )
    chat_id = reply_chat_id(update)
    context.user_data.setdefault("strip_name_mentions", False)
    manual = _manual_template_on(context)
    if _is_external_wizard(context):
        plat = str(context.user_data.get("stream_platform") or "").strip().lower()
        plat_label = t(f"platform_{plat}", lang) if plat else plat
        prompt_key = "channel_found_external"
        if plat == "kick":
            prompt_key = "channel_found_external_kick"
        elif plat == "vkplay":
            prompt_key = "channel_found_external_vkplay"
        elif plat == "youtube":
            prompt_key = "channel_found_external_youtube"
        elif plat == "tiktok":
            prompt_key = "channel_found_external_tiktok"
        text = t(
            prompt_key,
            lang,
            display_name=html.escape(display),
            platform=html.escape(plat_label or plat),
        )
    else:
        text = t(
            "channel_found",
            lang,
            display_name=html.escape(display),
            placeholders_link=placeholders_link_html(lang),
        )
    if _end_stream_stats_available(context):
        text = f"{text}\n\n{t('end_stream_stats_hint', lang)}"
    await _send_prompt_with_wizard_inline(
        context.bot,
        chat_id,
        text,
        lang,
        inline_markup=_template_step_keyboard(
            context, lang, show_back=True
        ),
        update=update,
        back=True,
        disable_web_page_preview=True,
    )
    _set_wizard_back(context, _wz()["TEMPLATE"])
    return _wz()["TEMPLATE"]

async def _go_image_ask_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    target = update.effective_message or update.callback_query.message
    chat_id = reply_chat_id(update)
    has_image = bool(
        context.user_data.get("edit_sub_id") and context.user_data.get("edit_has_image")
    )
    prompt = _image_step_prompt(context, lang, has_image=has_image)
    fid = context.user_data.get("image_file_id")
    markup = _image_step_keyboard(context, lang, has_image=has_image, fid=fid)
    if update.callback_query:
        await context.bot.send_message(
            chat_id,
            prompt,
            reply_markup=markup,
        )
    else:
        await target.reply_text(
            prompt,
            reply_markup=markup,
        )
    _set_wizard_back(context, _wz()["IMAGE_ASK"])
    return _wz()["IMAGE_ASK"]

async def _go_ignore_keywords_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not await prem.advanced_mode_on(context.bot, db, user_id, channel=_wizard_channel(context)):
        context.user_data["ignore_keywords"] = ""
        context.user_data["use_global_ignore"] = False
        return await _go_after_ignore_keywords(update, context, lang)
    if context.user_data.get("advanced_options_done") and not context.user_data.get(
        "adv_want_ignore"
    ):
        context.user_data["ignore_keywords"] = ""
        context.user_data["use_global_ignore"] = False
        return await _go_after_ignore_keywords(update, context, lang)
    if not await prem.has_feature(
        context.bot, db, user_id, "ignore_keywords", channel=_wizard_channel(context)
    ):
        return await _show_premium_gate(
            update, context, feature="ignore_keywords", first_step=False
        )
    context.user_data.setdefault("use_global_ignore", False)
    context.user_data["ignore_keywords_as_cancel"] = False
    context.user_data["ignore_igdb_return"] = "wizard"
    from handlers.settings import _igdb_kb_flags

    show_igdb, has_igdb = _igdb_kb_flags(db, user_id)
    # Inline Back/Cancel (like template step). Reply pulse+delete is unreliable here.
    ignore_markup = ignore_keywords_keyboard(
        lang,
        use_global=bool(context.user_data.get("use_global_ignore")),
        show_back=True,
        show_cancel=True,
        show_igdb=show_igdb,
        has_igdb=has_igdb,
    )
    if update.callback_query:
        await context.bot.send_message(
            reply_chat_id(update),
            t("ignore_keywords_prompt", lang),
            parse_mode=ParseMode.HTML,
            reply_markup=ignore_markup,
        )
    else:
        await update.effective_message.reply_text(
            t("ignore_keywords_prompt", lang),
            parse_mode=ParseMode.HTML,
            reply_markup=ignore_markup,
        )
    _set_wizard_back(context, _wz()["IGNORE_KEYWORDS"])
    return _wz()["IGNORE_KEYWORDS"]


async def _go_after_image_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After image upload/skip: optional overlap screen, then continue."""
    return await _go_overlap_options_prompt(update, context, lang)


async def _go_overlap_options_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """Dedicated overlap-guard screen (like cover options)."""
    from i18n import overlap_options_keyboard

    if not context.user_data.get("adv_want_overlap"):
        context.user_data["block_overlap"] = False
        context.user_data["block_repeat_when_last"] = False
        context.user_data["adv_want_overlap_block"] = False
        context.user_data["adv_want_overlap_block_repeats"] = False
        return await _go_category_filter_prompt(update, context, lang)
    # Defaults off until the user ticks boxes on this screen.
    context.user_data.setdefault("adv_want_overlap_block", False)
    context.user_data.setdefault("adv_want_overlap_block_repeats", False)
    chat_id = reply_chat_id(update)
    text = t("overlap_options_prompt", lang)
    markup = overlap_options_keyboard(
        lang,
        block_overlap=bool(context.user_data.get("adv_want_overlap_block")),
        block_repeat_when_last=bool(
            context.user_data.get("adv_want_overlap_block_repeats")
        ),
    )
    if update.callback_query:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)
    _set_wizard_back(context, _wz()["OVERLAP_OPTIONS"])
    return _wz()["OVERLAP_OPTIONS"]


async def receive_overlap_options(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from i18n import overlap_options_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    action = (query.data or "").rsplit(":", 1)[-1]
    if action == "block":
        context.user_data["adv_want_overlap_block"] = not bool(
            context.user_data.get("adv_want_overlap_block")
        )
    elif action == "block_repeats":
        context.user_data["adv_want_overlap_block_repeats"] = not bool(
            context.user_data.get("adv_want_overlap_block_repeats")
        )
    elif action == "next":
        block = bool(context.user_data.get("adv_want_overlap_block"))
        reps = bool(context.user_data.get("adv_want_overlap_block_repeats"))
        if not block and not reps:
            context.user_data["adv_want_overlap"] = False
        context.user_data["block_overlap"] = block
        context.user_data["block_repeat_when_last"] = reps
        await retire_setup_card(context.bot, query, context)
        return await _go_category_filter_prompt(update, context, lang)
    else:
        return _wz()["OVERLAP_OPTIONS"]
    await query.edit_message_reply_markup(
        reply_markup=overlap_options_keyboard(
            lang,
            block_overlap=bool(context.user_data.get("adv_want_overlap_block")),
            block_repeat_when_last=bool(
                context.user_data.get("adv_want_overlap_block_repeats")
            ),
        )
    )
    return _wz()["OVERLAP_OPTIONS"]


_ADVOPT_FEATURE = {
    "ignore": "ignore_keywords",
    "categories": "category_filter",
    "delay": "delay",
    "end_edit": "advanced_mode",
    "repeat": "repeat",
    "repeats": "advanced_mode",
    "overlap": "advanced_mode",
    "delete": "delete_prev",
    "pin": "pin_message",
    "buttons": "custom_buttons",
    "schedule_cancel": "schedule_cancel",
    "multistream": "multistream",
    "collab": "advanced_mode",
    "streamer_topic": "advanced_mode",
}


def _show_category_filter_option(context: ContextTypes.DEFAULT_TYPE) -> bool:
    alert = context.user_data.get("alert_type")
    return alert in (None, "", "live", "category")


def _category_filter_list(context: ContextTypes.DEFAULT_TYPE) -> list[dict[str, str]]:
    cats = context.user_data.get("category_filter_list")
    if isinstance(cats, list):
        return cats  # type: ignore[return-value]
    parsed = parse_category_filter(str(context.user_data.get("category_filter") or ""))
    context.user_data["category_filter_list"] = parsed
    return parsed


def _persist_category_filter_ud(context: ContextTypes.DEFAULT_TYPE) -> None:
    cats = _category_filter_list(context)
    context.user_data["category_filter"] = dump_category_filter(cats)
    context.user_data["category_filter_list"] = cats


async def _go_category_filter_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not _show_category_filter_option(context):
        context.user_data["category_filter"] = ""
        context.user_data["category_filter_list"] = []
        context.user_data["adv_want_categories"] = False
        return await _go_ignore_keywords_prompt(update, context, lang)
    if context.user_data.get("advanced_options_done") and not context.user_data.get(
        "adv_want_categories"
    ):
        context.user_data["category_filter"] = ""
        context.user_data["category_filter_list"] = []
        return await _go_ignore_keywords_prompt(update, context, lang)
    if not await prem.has_feature(
        context.bot, db, user_id, "category_filter", channel=_wizard_channel(context)
    ):
        return await _show_premium_gate(
            update, context, feature="category_filter", first_step=False
        )
    cats = _category_filter_list(context)
    if cats:
        text = t(
            "category_filter_added",
            lang,
            name=cats[-1]["name"],
            count=len(cats),
            max=CATEGORY_FILTER_MAX,
            list=", ".join(c["name"] for c in cats),
        )
    else:
        text = t("category_filter_prompt", lang, max=CATEGORY_FILTER_MAX)
    markup = category_filter_nav_keyboard(lang, has_cats=bool(cats))
    msg = update.effective_message
    if update.callback_query and update.callback_query.message:
        try:
            await update.callback_query.edit_message_text(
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
        await msg.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    _set_wizard_back(context, _wz()["CATEGORY_FILTER"])
    return _wz()["CATEGORY_FILTER"]


async def _add_category_filter_cat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    cat: dict,
) -> int:
    cats = _category_filter_list(context)
    entry = {"id": str(cat["id"]), "name": str(cat.get("name") or "")}
    if not any(c["id"] == entry["id"] for c in cats):
        if len(cats) >= CATEGORY_FILTER_MAX:
            await update.effective_message.reply_text(
                t("category_filter_full", lang, max=CATEGORY_FILTER_MAX),
                reply_markup=category_filter_nav_keyboard(lang, has_cats=True),
            )
            return _wz()["CATEGORY_FILTER"]
        cats.append(entry)
    context.user_data.pop("catfilt_candidates", None)
    _persist_category_filter_ud(context)
    await update.effective_message.reply_text(
        t(
            "category_filter_added",
            lang,
            name=entry["name"],
            count=len(cats),
            max=CATEGORY_FILTER_MAX,
            list=", ".join(c["name"] for c in cats),
        ),
        reply_markup=category_filter_nav_keyboard(lang, has_cats=True),
        parse_mode=ParseMode.HTML,
    )
    return _wz()["CATEGORY_FILTER"]


async def receive_category_filter_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    if is_menu_button(update.effective_message.text or ""):
        return _wz()["CATEGORY_FILTER"]
    cats = _category_filter_list(context)
    if len(cats) >= CATEGORY_FILTER_MAX:
        await update.effective_message.reply_text(
            t("category_filter_full", lang, max=CATEGORY_FILTER_MAX),
            reply_markup=category_filter_nav_keyboard(lang, has_cats=True),
        )
        return _wz()["CATEGORY_FILTER"]
    query = (update.effective_message.text or "").strip()
    if not query:
        return _wz()["CATEGORY_FILTER"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    from request_progress import request_progress

    from search_normalize import rank_twitch_category_hits

    try:
        async with request_progress(
            context.bot, update.effective_chat.id, lang
        ):
            raw = await asyncio.to_thread(
                twitch.search_categories,
                query,
                first=CATEGORY_SEARCH_LIMIT,
                max_pages=2,
            )
    except Exception:
        logger.exception("category filter search failed")
        await update.effective_message.reply_text(
            t("category_filter_not_found", lang, query=query),
        )
        return _wz()["CATEGORY_FILTER"]
    candidates = rank_twitch_category_hits(
        raw, query, limit=CATEGORY_SEARCH_LIMIT
    )
    if not candidates:
        await update.effective_message.reply_text(
            t("category_filter_not_found", lang, query=query),
        )
        return _wz()["CATEGORY_FILTER"]
    if len(candidates) == 1:
        return await _add_category_filter_cat(update, context, lang, candidates[0])
    context.user_data["catfilt_candidates"] = candidates
    context.user_data["catfilt_search_page"] = 0
    db: Database = context.application.bot_data["db"]
    companies = db.igdb_company_labels_for_twitch_uids(
        [c["id"] for c in candidates]
    )
    context.user_data["catfilt_companies"] = companies
    await update.effective_message.reply_text(
        t("category_filter_pick", lang),
        reply_markup=category_filter_pick_keyboard(
            lang,
            candidates,
            companies=companies,
            page=0,
            page_size=CATEGORY_PICK_PAGE_SIZE,
        ),
    )
    return _wz()["CATEGORY_FILTER"]


async def receive_category_filter_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    data = query.data or ""
    if data == "catfilt:cancel":
        return await cancel(update, context)
    if data == "catfilt:back":
        return await wizard_back(update, context)
    if data == "catfilt:clear":
        context.user_data["category_filter_list"] = []
        context.user_data["category_filter"] = ""
        context.user_data.pop("catfilt_candidates", None)
        context.user_data.pop("catfilt_companies", None)
        context.user_data.pop("catfilt_search_page", None)
        await query.edit_message_text(
            t("category_filter_prompt", lang, max=CATEGORY_FILTER_MAX),
            reply_markup=category_filter_nav_keyboard(lang, has_cats=False),
        )
        return _wz()["CATEGORY_FILTER"]
    if data == "catfilt:done":
        cats = _category_filter_list(context)
        _persist_category_filter_ud(context)
        if not cats:
            context.user_data["adv_want_categories"] = False
            try:
                await query.edit_message_text(t("category_filter_empty_done", lang))
            except BadRequest:
                pass
        else:
            try:
                await retire_setup_card(context.bot, query, context)
            except BadRequest:
                pass
        return await _go_ignore_keywords_prompt(update, context, lang)
    if data == "catfilt:page:noop":
        return _wz()["CATEGORY_FILTER"]
    if data.startswith("catfilt:page:"):
        try:
            page = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return _wz()["CATEGORY_FILTER"]
        candidates = list(context.user_data.get("catfilt_candidates") or [])
        if not candidates:
            return _wz()["CATEGORY_FILTER"]
        companies = context.user_data.get("catfilt_companies") or {}
        if not isinstance(companies, dict):
            companies = {}
        context.user_data["catfilt_search_page"] = page
        try:
            await query.edit_message_reply_markup(
                reply_markup=category_filter_pick_keyboard(
                    lang,
                    candidates,
                    companies=companies,
                    page=page,
                    page_size=CATEGORY_PICK_PAGE_SIZE,
                )
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return _wz()["CATEGORY_FILTER"]
    if data.startswith("catfilt:pick:"):
        try:
            idx = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return _wz()["CATEGORY_FILTER"]
        candidates = list(context.user_data.get("catfilt_candidates") or [])
        if idx < 0 or idx >= len(candidates):
            return _wz()["CATEGORY_FILTER"]
        return await _add_category_filter_cat(update, context, lang, candidates[idx])
    return _wz()["CATEGORY_FILTER"]


async def _advopt_locked(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, *, refresh: bool = False
) -> frozenset[str]:
    cached = context.user_data.get("advopt_locked_cache")
    if not refresh and isinstance(cached, (set, frozenset)):
        return frozenset(cached)
    import alert_repeats as alert_reps

    db: Database = context.application.bot_data["db"]
    channel = _wizard_channel(context)
    locked: set[str] = set()
    for toggle, feature in _ADVOPT_FEATURE.items():
        entitled = await prem.has_feature(
            context.bot, db, user_id, feature, channel=channel
        )
        if toggle in ("repeats", "overlap"):
            entitled = alert_reps.beta_or_advanced_mode(
                db, user_id, has_advanced_mode=entitled
            )
        if not entitled:
            locked.add(toggle)
    frozen = frozenset(locked)
    context.user_data["advopt_locked_cache"] = frozen
    return frozen


async def _advanced_options_markup(
    context: ContextTypes.DEFAULT_TYPE, lang: str, user_id: int
):
    import beta as beta_features
    import custom_buttons as cbtn
    import donationalerts as da

    alert = context.user_data.get("alert_type")
    external = _is_external_wizard(context)
    show_preview = template_has_link(
        str(context.user_data.get("message_template") or "")
    )
    db: Database = context.application.bot_data["db"]
    show_buttons = beta_features.is_enabled(db, user_id, cbtn.BETA_FEATURE_ID)
    show_live_remind = (
        not external
        and alert == "upcoming"
        and beta_features.is_enabled(db, user_id, "live-remind-button")
    )
    show_schedule_cancel = (not external) and alert == "upcoming"
    show_multistream = (not external) and (alert == "live" or not alert)
    show_collab = (not external) and (alert == "live" or not alert)
    show_top_donations = (
        not external
        and alert == "end"
        and beta_features.is_enabled(db, user_id, da.BETA_FEATURE_ID)
    )
    show_categories = (not external) and _show_category_filter_option(context)
    show_streamer_topic = True
    import alert_repeats as alert_reps

    show_reps = (alert == "live" or not alert) and beta_features.is_enabled(
        db, user_id, alert_reps.BETA_FEATURE_ID
    )
    _sync_adv_preview_conflict(context)
    return advanced_options_keyboard(
        lang,
        want_image=bool(context.user_data.get("adv_want_image")),
        want_strip=bool(context.user_data.get("adv_want_strip")),
        want_ignore=bool(context.user_data.get("adv_want_ignore")),
        want_categories=bool(context.user_data.get("adv_want_categories")),
        want_delay=bool(context.user_data.get("adv_want_delay")),
        want_end_edit=bool(context.user_data.get("adv_want_end_edit")),
        want_repeat=bool(context.user_data.get("adv_want_repeat")),
        want_repeats=bool(context.user_data.get("adv_want_repeats")),
        want_overlap=bool(context.user_data.get("adv_want_overlap")),
        want_delete=bool(context.user_data.get("adv_want_delete")),
        want_pin=bool(context.user_data.get("adv_want_pin")),
        want_buttons=bool(context.user_data.get("adv_want_buttons")),
        want_chat=False,
        want_live_remind=bool(context.user_data.get("adv_want_live_remind")),
        want_schedule_cancel=bool(context.user_data.get("adv_want_schedule_cancel")),
        want_schedule_block_repeats=bool(
            context.user_data.get("adv_want_schedule_block_repeats")
        ),
        want_multistream=bool(context.user_data.get("adv_want_multistream")),
        want_collab=bool(context.user_data.get("adv_want_collab")),
        want_top_donations=bool(context.user_data.get("adv_want_top_donations")),
        want_preview=bool(context.user_data.get("adv_want_preview")),
        want_streamer_topic=bool(context.user_data.get("adv_want_streamer_topic")),
        want_silent=bool(context.user_data.get("adv_want_silent")),
        want_apply_defaults=bool(context.user_data.get("use_stream_defaults")),
        button_style=str(context.user_data.get("button_style") or ""),
        show_strip=True,
        show_ignore=True,
        show_chat=False,
        show_categories=show_categories,
        show_delay=alert != "upcoming",
        show_end_edit=(not external) and alert == "end",
        show_repeat=alert == "live" or not alert,
        show_repeats=show_reps,
        show_overlap=show_reps,
        show_preview=show_preview,
        show_buttons=show_buttons,
        show_live_remind=show_live_remind,
        show_schedule_block_repeats=(not external) and alert == "upcoming",
        show_schedule_cancel=show_schedule_cancel,
        show_multistream=show_multistream,
        show_collab=show_collab,
        show_top_donations=show_top_donations,
        show_streamer_topic=show_streamer_topic,
        show_silent=True,
        show_apply_defaults=not external,
        advanced_expanded=bool(context.user_data.get("advopt_advanced_expanded")),
        locked=await _advopt_locked(context, user_id),
    )


def _sync_adv_preview_conflict(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Image forces link preview off — no user-facing error."""
    if context.user_data.get("adv_want_image"):
        context.user_data["adv_want_preview"] = False


_ALERT_TYPE_INTRO_KINDS = ("live", "category", "upcoming", "end")


def _alert_type_intro(data: dict, lang: str) -> str:
    """One-line alert-type description, shown once on the wizard's first step."""
    if data.get("wizard_edit") or data.get("alert_type_desc_shown"):
        return ""
    kind = str(data.get("alert_type") or "")
    if kind not in _ALERT_TYPE_INTRO_KINDS:
        return ""
    return t(f"alert_type_desc_{kind}", lang)


def _with_alert_type_intro(data: dict, lang: str, text: str) -> str:
    intro = _alert_type_intro(data, lang)
    if not intro:
        return text
    data["alert_type_desc_shown"] = True
    return f"{intro}\n\n{text}"


async def _go_advanced_options_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    external = _is_external_wizard(context)
    context.user_data.setdefault("adv_want_image", False)
    context.user_data.setdefault(
        "adv_want_strip", bool(context.user_data.get("strip_name_mentions"))
    )
    context.user_data.setdefault("adv_want_ignore", False)
    context.user_data.setdefault("adv_want_streamer_topic", False)
    context.user_data.setdefault(
        "adv_want_silent", bool(context.user_data.get("disable_notification"))
    )
    if external:
        context.user_data.pop("adv_want_categories", None)
        context.user_data["category_filter"] = ""
        context.user_data["attach_chat_button"] = False
        context.user_data.pop("adv_want_multistream", None)
        context.user_data["multistream_channels"] = "[]"
        context.user_data.pop("adv_want_collab", None)
        context.user_data["notify_on_collab"] = False
        context.user_data.pop("adv_want_live_remind", None)
        context.user_data.pop("adv_want_schedule_block_repeats", None)
        context.user_data.pop("adv_want_schedule_cancel", None)
        context.user_data.pop("adv_want_top_donations", None)
        context.user_data["use_stream_defaults"] = False
    else:
        if _show_category_filter_option(context):
            context.user_data.setdefault("adv_want_categories", False)
        else:
            context.user_data.pop("adv_want_categories", None)
        context.user_data["attach_chat_button"] = False
    context.user_data.setdefault("adv_want_delay", False)
    context.user_data.setdefault("adv_want_end_edit", False)
    context.user_data.setdefault("adv_want_repeat", False)
    context.user_data.setdefault("adv_want_repeats", False)
    context.user_data.setdefault("adv_want_overlap", False)
    context.user_data.setdefault("adv_want_overlap_block", False)
    context.user_data.setdefault("adv_want_overlap_block_repeats", False)
    context.user_data.setdefault("adv_want_delete", False)
    context.user_data.setdefault("adv_want_pin", False)
    context.user_data.setdefault("adv_want_buttons", False)
    context.user_data.setdefault("button_style", "")
    has_link = template_has_link(
        str(context.user_data.get("message_template") or "")
    )
    if has_link:
        context.user_data.setdefault("adv_want_preview", True)
    else:
        context.user_data.pop("adv_want_preview", None)
    if not external:
        if context.user_data.get("alert_type") == "upcoming":
            context.user_data.setdefault("adv_want_live_remind", False)
            context.user_data.setdefault("adv_want_schedule_block_repeats", False)
            context.user_data.setdefault("adv_want_schedule_cancel", False)
            context.user_data.pop("adv_want_multistream", None)
        else:
            context.user_data.pop("adv_want_live_remind", None)
            context.user_data.pop("adv_want_schedule_block_repeats", None)
            context.user_data.pop("adv_want_schedule_cancel", None)
            if context.user_data.get("alert_type") == "live" or not context.user_data.get(
                "alert_type"
            ):
                context.user_data.setdefault("adv_want_multistream", False)
                context.user_data.setdefault("adv_want_collab", False)
            else:
                context.user_data.pop("adv_want_multistream", None)
                context.user_data.pop("adv_want_collab", None)
        if context.user_data.get("alert_type") == "end":
            context.user_data.setdefault("adv_want_top_donations", False)
        else:
            context.user_data.pop("adv_want_top_donations", None)
    _sync_adv_preview_conflict(context)
    context.user_data.pop("advanced_options_done", None)
    # Fresh premium-lock snapshot for this screen; toggles reuse the cache.
    context.user_data.pop("advopt_locked_cache", None)
    context.user_data.setdefault("advopt_advanced_expanded", False)
    chat_id = reply_chat_id(update)
    user_id = update.effective_user.id
    text = advanced_options_prompt_html(lang)
    markup = await _advanced_options_markup(context, lang, user_id)
    if update.callback_query:
        await context.bot.send_message(
            chat_id,
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    else:
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    _set_wizard_back(context, _wz()["ADVANCED_OPTIONS"])
    return _wz()["ADVANCED_OPTIONS"]


async def receive_advanced_options_section(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Expand / collapse «Продвинутые настройки» rows on Extras."""
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    await query.answer()
    context.user_data["advopt_advanced_expanded"] = not bool(
        context.user_data.get("advopt_advanced_expanded")
    )
    await query.edit_message_reply_markup(
        reply_markup=await _advanced_options_markup(
            context, lang, query.from_user.id
        )
    )
    return _wz()["ADVANCED_OPTIONS"]


async def receive_advanced_options_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    flag = query.data.split(":")[-1]
    if flag == "apply_defaults":
        db: Database = context.application.bot_data["db"]
        turning_on = not bool(context.user_data.get("use_stream_defaults"))
        if turning_on:
            from stream_alert_defaults import (
                apply_defaults_to_user_data,
                defaults_ready_to_apply,
            )

            defaults = db.get_stream_alert_defaults(query.from_user.id)
            if not defaults_ready_to_apply(defaults):
                await query.answer(
                    t("stream_defaults_need_template", lang), show_alert=True
                )
                return _wz()["ADVANCED_OPTIONS"]
            apply_defaults_to_user_data(
                context.user_data,
                defaults,
                alert_type=str(context.user_data.get("alert_type") or "live"),
            )
        else:
            context.user_data["use_stream_defaults"] = False
        await query.answer()
        await query.edit_message_reply_markup(
            reply_markup=await _advanced_options_markup(
                context, lang, query.from_user.id
            )
        )
        return _wz()["ADVANCED_OPTIONS"]
    if context.user_data.get("use_stream_defaults"):
        await query.answer(t("stream_defaults_locked", lang), show_alert=True)
        return _wz()["ADVANCED_OPTIONS"]
    key = {
        "image": "adv_want_image",
        "strip": "adv_want_strip",
        "ignore": "adv_want_ignore",
        "categories": "adv_want_categories",
        "delay": "adv_want_delay",
        "end_edit": "adv_want_end_edit",
        "repeat": "adv_want_repeat",
        "repeats": "adv_want_repeats",
        "overlap": "adv_want_overlap",
        "delete": "adv_want_delete",
        "pin": "adv_want_pin",
        "buttons": "adv_want_buttons",
        "live_remind": "adv_want_live_remind",
        "top_donations": "adv_want_top_donations",
        "preview": "adv_want_preview",
        "schedule_block_repeats": "adv_want_schedule_block_repeats",
        "schedule_cancel": "adv_want_schedule_cancel",
        "multistream": "adv_want_multistream",
        "collab": "adv_want_collab",
        "streamer_topic": "adv_want_streamer_topic",
        "silent": "adv_want_silent",
    }.get(flag)
    if not key:
        await query.answer()
        return _wz()["ADVANCED_OPTIONS"]
    if flag == "categories" and not _show_category_filter_option(context):
        await query.answer()
        return _wz()["ADVANCED_OPTIONS"]
    if flag in ("repeats", "overlap"):
        import alert_repeats as alert_reps
        import beta as beta_features

        db: Database = context.application.bot_data["db"]
        if context.user_data.get("alert_type") not in (None, "", "live") or not (
            beta_features.is_enabled(db, query.from_user.id, alert_reps.BETA_FEATURE_ID)
        ):
            await query.answer()
            return _wz()["ADVANCED_OPTIONS"]
    if flag == "live_remind":
        import beta as beta_features

        db: Database = context.application.bot_data["db"]
        if context.user_data.get("alert_type") != "upcoming" or not beta_features.is_enabled(
            db,
            query.from_user.id,
            "live-remind-button",
        ):
            await query.answer()
            return _wz()["ADVANCED_OPTIONS"]
    if flag == "schedule_cancel":
        if context.user_data.get("alert_type") != "upcoming":
            await query.answer()
            return _wz()["ADVANCED_OPTIONS"]
    if flag == "multistream":
        if context.user_data.get("alert_type") != "live":
            await query.answer()
            return _wz()["ADVANCED_OPTIONS"]
    if flag == "collab":
        if context.user_data.get("alert_type") != "live":
            await query.answer()
            return _wz()["ADVANCED_OPTIONS"]
    if flag == "top_donations":
        import beta as beta_features
        import donationalerts as da

        db: Database = context.application.bot_data["db"]
        if context.user_data.get("alert_type") != "end" or not beta_features.is_enabled(
            db,
            query.from_user.id,
            da.BETA_FEATURE_ID,
        ):
            await query.answer()
            return _wz()["ADVANCED_OPTIONS"]
    if flag == "preview" and not template_has_link(
        str(context.user_data.get("message_template") or "")
    ):
        await query.answer()
        return _wz()["ADVANCED_OPTIONS"]
    if flag == "end_edit" and context.user_data.get("alert_type") != "end":
        await query.answer()
        return _wz()["ADVANCED_OPTIONS"]
    turning_on = not bool(context.user_data.get(key))
    feature = _ADVOPT_FEATURE.get(flag)
    if turning_on and feature:
        db: Database = context.application.bot_data["db"]
        entitled = await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            feature,
            channel=_wizard_channel(context),
        )
        if flag in ("repeats", "overlap"):
            import alert_repeats as alert_reps

            entitled = alert_reps.beta_or_advanced_mode(
                db, query.from_user.id, has_advanced_mode=entitled
            )
        if not entitled:
            from premium_handlers import open_premium_intent_screen

            await query.answer(t("advanced_options_premium_only", lang), show_alert=True)
            await open_premium_intent_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="advanced_options",
                feature=str(feature or ""),
            )
            return _wz()["ADVANCED_OPTIONS"]
    # Flip + answer immediately; locked premium flags are cached for this screen.
    context.user_data[key] = turning_on
    if flag == "overlap" and not turning_on:
        # Subs stay off by default; cleared when master is unchecked.
        context.user_data["adv_want_overlap_block"] = False
        context.user_data["adv_want_overlap_block_repeats"] = False
        context.user_data["block_overlap"] = False
        context.user_data["block_repeat_when_last"] = False
    if not (
        context.user_data.get("adv_want_buttons")
        or context.user_data.get("adv_want_live_remind")
    ):
        context.user_data["button_style"] = ""
    _sync_adv_preview_conflict(context)
    await query.answer()
    await query.edit_message_reply_markup(
        reply_markup=await _advanced_options_markup(
            context, lang, query.from_user.id
        )
    )
    if flag == "top_donations" and turning_on:
        await _maybe_prompt_donationalerts_oauth(
            context.bot, context.application.bot_data["db"], query.from_user.id, lang
        )
    return _wz()["ADVANCED_OPTIONS"]


async def _commit_advanced_options_from_checkboxes(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> None:
    """Apply «Дополнительно» toggles into create payload (Next)."""
    locked = await _advopt_locked(context, user_id)
    for toggle, ud_key in (
        ("ignore", "adv_want_ignore"),
        ("categories", "adv_want_categories"),
        ("delay", "adv_want_delay"),
        ("end_edit", "adv_want_end_edit"),
        ("repeat", "adv_want_repeat"),
        ("repeats", "adv_want_repeats"),
        ("overlap", "adv_want_overlap"),
        ("delete", "adv_want_delete"),
        ("pin", "adv_want_pin"),
        ("buttons", "adv_want_buttons"),
        ("schedule_cancel", "adv_want_schedule_cancel"),
        ("multistream", "adv_want_multistream"),
        ("collab", "adv_want_collab"),
        ("streamer_topic", "adv_want_streamer_topic"),
        ("silent", "adv_want_silent"),
    ):
        if toggle in locked:
            context.user_data[ud_key] = False
    context.user_data["advanced_options_done"] = True
    if not context.user_data.get("adv_want_streamer_topic"):
        context.user_data["streamer_topic_enabled"] = False
    if not context.user_data.get("adv_want_ignore"):
        context.user_data["ignore_keywords"] = ""
        context.user_data["use_global_ignore"] = False
    if not context.user_data.get("adv_want_categories"):
        context.user_data["category_filter"] = ""
        context.user_data["category_filter_list"] = []
    if not context.user_data.get("adv_want_delay"):
        context.user_data["delay_minutes"] = 0
    if context.user_data.get("alert_type") == "end":
        context.user_data["end_edit_live_alert"] = bool(
            context.user_data.get("adv_want_end_edit")
        )
    else:
        context.user_data["end_edit_live_alert"] = False
        context.user_data["adv_want_end_edit"] = False
    if not context.user_data.get("adv_want_repeat"):
        context.user_data["suppress_repeat_minutes"] = 0
    if not context.user_data.get("adv_want_repeats"):
        context.user_data["repeat_notify_minutes"] = ""
    if not context.user_data.get("adv_want_overlap"):
        context.user_data["block_overlap"] = False
        context.user_data["block_repeat_when_last"] = False
        context.user_data["adv_want_overlap_block"] = False
        context.user_data["adv_want_overlap_block_repeats"] = False
    else:
        # Final flags set on dedicated OVERLAP_OPTIONS screen (defaults off).
        context.user_data.setdefault("adv_want_overlap_block", False)
        context.user_data.setdefault("adv_want_overlap_block_repeats", False)
        context.user_data["block_overlap"] = False
        context.user_data["block_repeat_when_last"] = False
    if not context.user_data.get("adv_want_delete"):
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["delete_other_alerts"] = False
    if not context.user_data.get("adv_want_pin"):
        context.user_data["pin_message"] = False
    else:
        context.user_data["pin_message"] = True
    if not context.user_data.get("adv_want_buttons"):
        context.user_data["custom_buttons"] = "[]"
        context.user_data["custom_buttons_list"] = []
    if not context.user_data.get("adv_want_multistream"):
        context.user_data["multistream_channels"] = "[]"
        context.user_data["multistream_list"] = []
    if context.user_data.get("alert_type") == "live" and context.user_data.get(
        "adv_want_collab"
    ):
        context.user_data["notify_on_collab"] = True
    else:
        context.user_data["notify_on_collab"] = False
        context.user_data["adv_want_collab"] = False
        context.user_data["collab_message_template"] = ""
        context.user_data["collab_edit_previous"] = False
    context.user_data["attach_chat_button"] = False
    if context.user_data.get("alert_type") == "upcoming":
        context.user_data["attach_live_remind_button"] = bool(
            context.user_data.get("adv_want_live_remind")
        )
        context.user_data["schedule_reminder_block_repeats"] = bool(
            context.user_data.get("adv_want_schedule_block_repeats")
        )
        want_cancel = bool(context.user_data.get("adv_want_schedule_cancel"))
        context.user_data["notify_on_schedule_cancel"] = want_cancel
        if not want_cancel:
            context.user_data["schedule_cancel_template"] = ""
    else:
        context.user_data["attach_live_remind_button"] = False
        context.user_data["schedule_reminder_block_repeats"] = False
        context.user_data["notify_on_schedule_cancel"] = False
        context.user_data["schedule_cancel_template"] = ""
    if context.user_data.get("alert_type") == "end" and context.user_data.get(
        "adv_want_top_donations"
    ):
        context.user_data["top_donations"] = True
    else:
        context.user_data["top_donations"] = False
        context.user_data["top_donations_template"] = ""
    if not (
        context.user_data.get("adv_want_buttons")
        or context.user_data.get("attach_live_remind_button")
    ):
        context.user_data["button_style"] = ""
    _sync_adv_preview_conflict(context)
    has_link = template_has_link(
        str(context.user_data.get("message_template") or "")
    )
    want_preview = bool(context.user_data.get("adv_want_preview")) if has_link else False
    if context.user_data.get("adv_want_image") or not has_link:
        want_preview = False
        context.user_data["adv_want_preview"] = False
    context.user_data["disable_link_preview"] = not want_preview
    context.user_data["strip_name_mentions"] = bool(
        context.user_data.get("adv_want_strip")
    )
    context.user_data["disable_notification"] = bool(
        context.user_data.get("adv_want_silent")
    )


async def receive_advanced_options_next(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    await _commit_advanced_options_from_checkboxes(context, query.from_user.id)
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    if context.user_data.get("notify_on_collab") and not str(
        context.user_data.get("collab_message_template") or ""
    ).strip():
        from handlers.collab import maybe_prompt_collab_oauth

        needs_oauth = await maybe_prompt_collab_oauth(
            context.bot,
            context.application.bot_data["db"],
            context.application.bot_data["twitch"],
            query.from_user.id,
            lang,
        )
        if needs_oauth:
            # Auth first; template prompt follows in complete_collab_oauth.
            context.user_data["collab_template_after_oauth"] = True
            _set_wizard_back(context, _wz()["COLLAB_TEMPLATE"])
            return _wz()["COLLAB_TEMPLATE"]
        return await _go_collab_template_prompt(update, context, lang)
    if context.user_data.get("top_donations") and not str(
        context.user_data.get("top_donations_template") or ""
    ).strip():
        await _maybe_prompt_donationalerts_oauth(
            context.bot, context.application.bot_data["db"], query.from_user.id, lang
        )
        return await _go_top_donations_template_prompt(update, context, lang)
    if context.user_data.get("adv_want_image"):
        return await _go_image_ask_prompt(update, context, lang)
    context.user_data.pop("image_file_id", None)
    context.user_data["image_position"] = ""
    return await _go_after_image_step(update, context, lang)


async def _maybe_prompt_donationalerts_oauth(
    bot, db: Database, user_id: int, lang: str
) -> None:
    import donationalerts as da
    from health import create_pending_login_state

    if db.get_donationalerts_auth(user_id) is not None:
        return
    if not da.configured():
        await bot.send_message(
            chat_id=user_id, text=t("top_donations_oauth_unavailable", lang)
        )
        return
    try:
        state = create_pending_login_state(user_id, lang, purpose="donationalerts")
        url = da.build_authorize_url(state=state)
    except Exception:
        logger.exception("DonationAlerts OAuth URL failed for user %s", user_id)
        await bot.send_message(
            chat_id=user_id, text=t("top_donations_oauth_unavailable", lang)
        )
        return
    await bot.send_message(
        chat_id=user_id,
        text=t("top_donations_oauth_prompt", lang),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("top_donations_oauth_button", lang), url=url
                    )
                ]
            ]
        ),
    )


async def _go_top_donations_template_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    chat_id = reply_chat_id(update)
    text = t("top_donations_template_prompt", lang)
    if update.callback_query:
        await context.bot.send_message(
            chat_id, text, reply_markup=_wizard(lang, back=True)
        )
    else:
        await update.effective_message.reply_text(
            text, reply_markup=_wizard(lang, back=True)
        )
    _set_wizard_back(context, _wz()["TOP_DONATIONS_TEMPLATE"])
    return _wz()["TOP_DONATIONS_TEMPLATE"]


async def _go_collab_template_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    chat_id = reply_chat_id(update)
    text = t(
        "collab_template_prompt",
        lang,
        placeholders_link=placeholders_link_html(lang),
    )
    markup = _wizard(lang, back=True)
    if update.callback_query:
        await context.bot.send_message(
            chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
    else:
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
    _set_wizard_back(context, _wz()["COLLAB_TEMPLATE"])
    return _wz()["COLLAB_TEMPLATE"]


async def receive_collab_template(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if text in all_btn_texts("wizard_cancel"):
        return await cancel(update, context)
    if text in all_btn_texts("wizard_back") or text in all_wizard_nav_buttons():
        return await wizard_back(update, context)
    if is_menu_button(text):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["COLLAB_TEMPLATE"]
    if not text:
        await update.effective_message.reply_text(
            t(
                "collab_template_prompt",
                lang,
                placeholders_link=placeholders_link_html(lang),
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_wizard(lang, back=True),
        )
        return _wz()["COLLAB_TEMPLATE"]
    collab_tmpl = message_text_for_template(update.effective_message)
    context.user_data["collab_message_template"] = collab_tmpl
    context.user_data["notify_on_collab"] = True
    context.user_data["adv_want_collab"] = True
    context.user_data.setdefault("collab_edit_previous", False)
    return await _go_collab_notify_mode_prompt(update, context, lang)


async def _go_collab_notify_mode_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    from i18n import collab_notify_mode_keyboard

    chat_id = reply_chat_id(update)
    text = t("collab_notify_mode_prompt", lang)
    markup = collab_notify_mode_keyboard(
        lang,
        edit_previous=bool(context.user_data.get("collab_edit_previous")),
    )
    if update.callback_query:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)
    _set_wizard_back(context, _wz()["COLLAB_NOTIFY_MODE"])
    return _wz()["COLLAB_NOTIFY_MODE"]


async def _continue_after_collab_notify_mode(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    if context.user_data.get("top_donations") and not str(
        context.user_data.get("top_donations_template") or ""
    ).strip():
        await _maybe_prompt_donationalerts_oauth(
            context.bot, context.application.bot_data["db"], update.effective_user.id, lang
        )
        return await _go_top_donations_template_prompt(update, context, lang)
    if context.user_data.get("adv_want_image"):
        return await _go_image_ask_prompt(update, context, lang)
    context.user_data.pop("image_file_id", None)
    context.user_data["image_position"] = ""
    return await _go_after_image_step(update, context, lang)


async def receive_collab_notify_mode(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from i18n import collab_notify_mode_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    action = (query.data or "").rsplit(":", 1)[-1]
    if action == "new":
        context.user_data["collab_edit_previous"] = False
    elif action == "edit":
        context.user_data["collab_edit_previous"] = True
    elif action == "next":
        if "collab_edit_previous" not in context.user_data:
            context.user_data["collab_edit_previous"] = False
        await retire_setup_card(context.bot, query, context)
        return await _continue_after_collab_notify_mode(update, context, lang)
    else:
        return _wz()["COLLAB_NOTIFY_MODE"]
    await query.edit_message_reply_markup(
        reply_markup=collab_notify_mode_keyboard(
            lang,
            edit_previous=bool(context.user_data.get("collab_edit_previous")),
        )
    )
    return _wz()["COLLAB_NOTIFY_MODE"]


async def receive_top_donations_template(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if text in all_btn_texts("wizard_cancel"):
        return await cancel(update, context)
    if text in all_btn_texts("wizard_back") or text in all_wizard_nav_buttons():
        return await wizard_back(update, context)
    if is_menu_button(text):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["TOP_DONATIONS_TEMPLATE"]
    if not text:
        await update.effective_message.reply_text(t("template_empty", lang))
        return _wz()["TOP_DONATIONS_TEMPLATE"]
    context.user_data["top_donations_template"] = message_text_for_template(
        update.effective_message
    )
    context.user_data["top_donations"] = True
    if context.user_data.get("adv_want_image"):
        return await _go_image_ask_prompt(update, context, lang)
    context.user_data.pop("image_file_id", None)
    context.user_data["image_position"] = ""
    return await _go_after_image_step(update, context, lang)


async def complete_donationalerts_oauth(
    application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    from i18n import DEFAULT_LOCALE

    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    if error:
        await application.bot.send_message(
            chat_id=owner_id,
            text=t("top_donations_oauth_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    info = token_info or {}
    access = str(info.get("access_token") or "")
    refresh = str(info.get("refresh_token") or "")
    da_user_id = str(info.get("da_user_id") or "")
    da_code = str(info.get("da_code") or "")
    if not access or not refresh or not da_user_id:
        await application.bot.send_message(
            chat_id=owner_id,
            text=t("top_donations_oauth_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    try:
        expires_at = int(info.get("access_expires_at") or 0)
        db.upsert_donationalerts_auth(
            owner_id,
            da_user_id=da_user_id,
            da_code=da_code,
            refresh_token=refresh,
            access_token=access,
            access_expires_at=expires_at,
        )
    except Exception as exc:
        # Avoid logger.exception — access/refresh may sit in locals (CodeQL).
        logger.error(
            "DonationAlerts auth persist failed (%s)",
            type(exc).__name__,
        )
        await application.bot.send_message(
            chat_id=owner_id,
            text=t("top_donations_oauth_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    await application.bot.send_message(
        chat_id=owner_id,
        text=t("top_donations_oauth_done", lang),
        reply_markup=_menu(lang, owner_id),
    )


async def _go_link_preview_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    chat_id = reply_chat_id(update)
    text = t("link_preview_prompt", lang)
    markup = link_preview_keyboard(lang)
    if update.callback_query:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)
    _set_wizard_back(context, _wz()["LINK_PREVIEW"])
    return _wz()["LINK_PREVIEW"]

async def _go_delay_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not await prem.advanced_mode_on(context.bot, db, user_id, channel=_wizard_channel(context)):
        context.user_data["delay_minutes"] = 0
        return await _continue_after_delay(update, context, lang)
    if context.user_data.get("advanced_options_done") and not context.user_data.get(
        "adv_want_delay"
    ):
        context.user_data["delay_minutes"] = 0
        return await _continue_after_delay(update, context, lang)
    if not await prem.has_feature(
        context.bot, db, user_id, "delay", channel=_wizard_channel(context)
    ):
        return await _show_premium_gate(
            update, context, feature="delay", first_step=False
        )
    # Extras checkbox already chose delay — ask minutes, skip Yes/No.
    if context.user_data.get("advanced_options_done") and context.user_data.get(
        "adv_want_delay"
    ):
        context.user_data["after_delay_state"] = _wz()["DELAY_MINUTES"]
        await context.bot.send_message(
            reply_chat_id(update),
            t("delay_minutes_prompt", lang),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["DELAY_MINUTES"])
        return _wz()["DELAY_MINUTES"]
    chat_id = reply_chat_id(update)
    text = t("delay_prompt", lang)
    markup = delay_keyboard(lang)
    if update.callback_query:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)
    _set_wizard_back(context, _wz()["DELAY_SEND"])
    return _wz()["DELAY_SEND"]

async def _go_delay_minutes_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await update.effective_message.reply_text(
        t("delay_minutes_prompt", lang),
        reply_markup=_wizard(lang),
    )
    _set_wizard_back(context, _wz()["DELAY_MINUTES"])
    return _wz()["DELAY_MINUTES"]

def _wizard_channel(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    raw = context.user_data.get("twitch_username")
    return str(raw) if raw else None


def _external_image_caps(context: ContextTypes.DEFAULT_TYPE) -> tuple[bool, bool]:
    import stream_platforms as sp

    plat = str(context.user_data.get("stream_platform") or "").strip().lower()
    return (
        plat in sp.EXTERNAL_PREVIEW_PLATFORMS,
        plat in sp.EXTERNAL_COVER_PLATFORMS,
    )


def _platform_label(platform: str | None, lang: str) -> str:
    plat = str(platform or "twitch").strip().lower()
    if plat in ("", "twitch", "twitch_team"):
        return t("platform_twitch", lang)
    return t(f"platform_{plat}", lang)


def _stream_platform_label(context: ContextTypes.DEFAULT_TYPE, lang: str) -> str:
    return _platform_label(str(context.user_data.get("stream_platform") or "twitch"), lang)


def _image_step_prompt(
    context: ContextTypes.DEFAULT_TYPE, lang: str, *, has_image: bool
) -> str:
    own_only = _is_external_wizard(context)
    allow_preview, allow_cover = (
        _external_image_caps(context) if own_only else (True, True)
    )
    return image_cover_prompt(
        lang,
        platform_label=_stream_platform_label(context, lang),
        has_image=has_image,
        allow_stream_preview=allow_preview,
        allow_capture_preview=not own_only,
        allow_game_cover=allow_cover,
    )


def _image_step_keyboard(context, lang: str, *, has_image: bool, fid) -> object:
    own_only = _is_external_wizard(context)
    allow_preview, allow_cover = (
        _external_image_caps(context) if own_only else (False, False)
    )
    markup = image_edit_keyboard(
        lang,
        has_image=has_image,
        game_cover_on=is_game_cover_image(fid) if (not own_only or allow_cover) else False,
        ai_cover_on=is_ai_game_cover_image(fid) if (not own_only or allow_cover) else False,
        stream_preview_on=(
            is_stream_preview_image(fid) if (not own_only or allow_preview) else False
        ),
        stream_video_preview_on=(
            False if own_only else is_stream_video_preview_image(fid)
        ),
        stream_file_video_preview_on=(
            False if own_only else is_stream_file_video_preview_image(fid)
        ),
        own_only=own_only,
        allow_stream_preview=allow_preview,
        allow_game_cover=allow_cover,
    )
    return InlineKeyboardMarkup(
        list(markup.inline_keyboard)
        + [
            [
                InlineKeyboardButton(
                    t("btn_wizard_back", lang), callback_data="image_ask:back"
                )
            ]
        ]
    )


def _is_external_wizard(context: ContextTypes.DEFAULT_TYPE) -> bool:
    if context.user_data.get("external_stream"):
        return True
    plat = str(context.user_data.get("stream_platform") or "twitch").strip().lower()
    if plat in ("", "twitch", "twitch_team"):
        return False
    return True

async def _go_repeat_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    return await _prompt_repeat_step(update, context, lang)

async def _go_schedule_reminder_ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    return await _prompt_schedule_reminder_ask(update, context, lang)

async def _go_schedule_reminder_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    await update.effective_message.reply_text(
        t("schedule_reminder_minutes_prompt", lang),
        reply_markup=_wizard(lang),
    )
    _set_wizard_back(context, _wz()["SCHEDULE_REMINDER_MINUTES"])
    return _wz()["SCHEDULE_REMINDER_MINUTES"]

async def _go_repeats_minutes_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    await update.effective_message.reply_text(
        t("repeats_minutes_prompt", lang),
        reply_markup=_wizard(lang),
    )
    _set_wizard_back(context, _wz()["REPEATS_MINUTES"])
    return _wz()["REPEATS_MINUTES"]


async def receive_repeats_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from alert_repeats import format_repeat_notify_minutes, parse_repeat_notify_minutes

    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["REPEATS_MINUTES"]
    if raw == "0":
        context.user_data["repeat_notify_minutes"] = ""
        return await _go_after_repeats(update, context, lang)
    mins = parse_repeat_notify_minutes(raw)
    if not mins:
        await update.effective_message.reply_text(t("repeats_invalid", lang))
        return _wz()["REPEATS_MINUTES"]
    context.user_data["repeat_notify_minutes"] = format_repeat_notify_minutes(mins)
    return await _go_after_repeats(update, context, lang)


async def _go_after_repeat(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After restart-mute step: optional repeats CSV, then schedule reminders."""
    import alert_repeats as alert_reps
    import beta as beta_features

    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if (
        context.user_data.get("advanced_options_done")
        and context.user_data.get("adv_want_repeats")
        and (context.user_data.get("alert_type") in (None, "", "live"))
        and beta_features.is_enabled(db, user_id, alert_reps.BETA_FEATURE_ID)
    ):
        return await _go_repeats_minutes_prompt(update, context, lang)
    if not context.user_data.get("adv_want_repeats"):
        context.user_data["repeat_notify_minutes"] = ""
    return await _go_after_repeats(update, context, lang)


async def _go_after_repeats(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After optional scheduled repeats: schedule reminders / dest."""
    context.user_data.setdefault("schedule_reminder_minutes", 0)
    context.user_data.setdefault("schedule_reminder_configured", False)
    context.user_data.pop("schedule_reminder_offered", None)
    if context.user_data.get("skip_schedule_check"):
        return await _go_before_dest_step(update, context, lang)
    if context.user_data.get("alert_type") == "upcoming":
        context.user_data["notify_on_live"] = False
        context.user_data["notify_on_end"] = False
        return await _go_schedule_reminder_minutes(update, context, lang)
    twitch: TwitchClient = context.application.bot_data["twitch"]
    uid = str(context.user_data.get("twitch_user_id") or "")
    has_schedule = False
    if uid:
        try:
            has_schedule = await asyncio.to_thread(twitch.has_channel_schedule, uid)
        except Exception:
            logger.exception("Twitch schedule check failed for %s", uid)
    if not has_schedule:
        return await _go_before_dest_step(update, context, lang)
    return await _prompt_schedule_reminder_ask(update, context, lang)

async def _go_dest_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    return await _prompt_dest_step(update, context, lang)

async def wizard_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    lang = _user_lang(context, update.effective_user.id)
    state = context.user_data.get("wizard_back_state")
    if state == _wz()["AI_SUB_CONFIRM"]:
        from handlers.ai_subscription import go_ai_sub_prompt_from_back

        return await go_ai_sub_prompt_from_back(update, context, lang)
    if state == _wz()["AI_SUB_PROMPT"]:
        if context.user_data.get("ai_sub_editing_description") and context.user_data.get(
            "ai_sub_intent"
        ):
            from handlers.ai_subscription import go_ai_sub_confirm_from_back

            return await go_ai_sub_confirm_from_back(update, context, lang)
        for key in (
            "ai_sub_intent",
            "ai_sub_twitch_user_id",
            "ai_sub_twitch_display_name",
            "ai_sub_advanced_note",
            "ai_sub_editing_description",
            "ai_sub_flow",
            "ai_sub_pending",
            "ai_sub_cover_hint",
        ):
            context.user_data.pop(key, None)
        return await _go_alert_type_prompt(update, context, lang)
    if state == _wz()["CHANNEL"]:
        # Drop channel + everything after it. Keep alert_type + early dest when present.
        keep_early_dest = bool(
            context.user_data.get("dest_early_set")
            or context.user_data.get("dest_phase") == "early"
            or context.user_data.get("alert_type")
            in ("live", "end", "category", "upcoming")
        )
        for key in (
            "twitch_username",
            "twitch_user_id",
            "twitch_display_name",
            "channel_input_was_url",
            "message_template",
            "pending_template",
            "pending_template_preview_disabled",
            "image_file_id",
            "image_position",
            "ignore_keywords",
            "use_global_ignore",
            "category_filter",
            "category_filter_list",
            "catfilt_candidates",
            "advanced_options_done",
            "adv_want_image",
            "adv_want_strip",
            "adv_want_ignore",
            "adv_want_categories",
            "adv_want_delay",
            "adv_want_end_edit",
            "adv_want_repeat",
            "adv_want_delete",
            "adv_want_pin",
            "adv_want_buttons",
            "adv_want_chat",
            "adv_want_live_remind",
            "adv_want_schedule_block_repeats",
            "adv_want_schedule_cancel",
            "adv_want_multistream",
            "adv_want_top_donations",
            "adv_want_preview",
            "notify_on_schedule_cancel",
            "schedule_cancel_template",
            "disable_link_preview",
            "disable_notification",
            "strip_name_mentions",
            "attach_chat_button",
            "attach_live_remind_button",
            "top_donations",
            "top_donations_template",
            "notify_on_collab",
            "collab_message_template",
            "collab_edit_previous",
            "adv_want_collab",
            "custom_buttons",
            "custom_buttons_list",
            "multistream_channels",
            "multistream_list",
            "cbtn_awaiting",
            "cbtn_edit_index",
            "delay_minutes",
            "suppress_repeat_minutes",
            "schedule_reminder_minutes",
            "schedule_reminder_configured",
            "schedule_reminder_offered",
            "after_delay_state",
            "delete_previous",
            "pin_message",
            "notify_delete_fail",
            "delete_other_alerts",
            "delete_previous_after_minutes",
            "pin_unpin_after_minutes",
            "edit_sub_id",
        ):
            context.user_data.pop(key, None)
        if keep_early_dest:
            if await _wizard_skip_early_dest(context, update.effective_user.id):
                # Test variant never shows early dest — back from channel → type.
                return await _go_alert_type_prompt(update, context, lang)
            # Re-open early destination step (preserve dest_* if already set).
            return await _prompt_dest_step(update, context, lang, phase="early")
        for key in (
            "dest_type",
            "pending_chat_id",
            "pending_thread_id",
            "discord_webhook",
            "webhook_url",
            "webhook_secret",
            "dest_early_set",
            "dest_phase",
            "alert_type",
            "notify_on_live",
            "notify_on_end",
            "notify_on_category_change",
            "skip_schedule_check",
        ):
            context.user_data.pop(key, None)
        return await _go_alert_type_prompt(update, context, lang)
    if state == _wz()["TEMPLATE"]:
        context.user_data.pop("pending_template", None)
        context.user_data.pop("pending_template_preview_disabled", None)
        return await _go_channel_prompt(update, context, lang)
    if state == _wz()["TEMPLATE_LINK"]:
        return await _go_template_prompt(update, context, lang)
    if state == _wz()["EDIT_TEMPLATE"]:
        if context.user_data.get("editing_defaults"):
            from handlers.stream_defaults import reshow_defaults_after_edit

            return await reshow_defaults_after_edit(update, context, lang)
        db: Database = context.application.bot_data["db"]
        owner_id = update.effective_user.id
        sub_id = context.user_data.get("edit_sub_id")
        sub = db.get_subscription(int(sub_id), owner_id) if sub_id else None
        if not sub:
            context.user_data.clear()
            await update.effective_message.reply_text(
                t("cancelled", lang), reply_markup=_menu(lang, owner_id)
            )
            return ConversationHandler.END
        section = str(context.user_data.get("edit_section") or "root")
        if section not in ("root", "message", "when", "look", "other"):
            section = "root"
        context.user_data["edit_section"] = section
        show_adv = await prem.advanced_mode_on(
            context.bot, db, owner_id, channel=sub.twitch_username
        )
        text = _edit_menu_text(
            lang,
            sub_id=_owner_sub_number(db, owner_id, int(sub_id)),
            username=sub.twitch_username,
            show_advanced=show_adv,
            section=section,
        )
        markup = _edit_options_for_sub(
            sub, lang, show_advanced=show_adv, db=db, section=section
        )
        query = update.callback_query
        if query is not None:
            try:
                await query.edit_message_text(
                    text,
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                return ConversationHandler.END
            except BadRequest:
                pass
        await context.bot.send_message(
            reply_chat_id(update),
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END
    if state == _wz()["MANUAL_TEMPLATE_CONFIRM"]:
        return await _abort_manual_template_confirm(update, context, lang)
    if state == _wz()["CHANNEL_DUP"]:
        return await _go_channel_prompt(update, context, lang)
    if state == _wz()["OVERLAP_OPTIONS"]:
        if context.user_data.get("adv_want_image"):
            return await _go_image_ask_prompt(update, context, lang)
        return await _go_advanced_options_prompt(update, context, lang)
    if state == _wz()["IMAGE_ASK"]:
        from stream_alert_defaults import is_edit_flow

        if is_edit_flow(context.user_data):
            if context.user_data.get("editing_defaults"):
                from handlers.stream_defaults import reshow_defaults_after_edit

                return await reshow_defaults_after_edit(update, context, lang)
            owner_id = update.effective_user.id
            context.user_data.clear()
            await update.effective_message.reply_text(
                t("cancelled", lang),
                reply_markup=_menu(lang, owner_id),
            )
            return ConversationHandler.END
        return await _go_advanced_options_prompt(update, context, lang)
    if state == _wz()["TOP_DONATIONS_TEMPLATE"]:
        return await _go_advanced_options_prompt(update, context, lang)
    if state == _wz()["COLLAB_NOTIFY_MODE"]:
        return await _go_collab_template_prompt(update, context, lang)
    if state == _wz()["COLLAB_TEMPLATE"]:
        return await _go_advanced_options_prompt(update, context, lang)
    if state == _wz()["IMAGE_UPLOAD"]:
        return await _go_image_ask_prompt(update, context, lang)
    if state == _wz()["IMAGE_POSITION"]:
        from stream_alert_defaults import is_edit_flow

        await update.effective_message.reply_text(
            t("image_send_prompt", lang),
            reply_markup=_wizard(
                lang, back=not is_edit_flow(context.user_data)
            ),
        )
        _set_wizard_back(context, _wz()["IMAGE_UPLOAD"])
        return _wz()["IMAGE_UPLOAD"]
    if state == _wz()["CATEGORY_FILTER"]:
        if context.user_data.get("adv_want_overlap"):
            return await _go_overlap_options_prompt(update, context, lang)
        if context.user_data.get("adv_want_image"):
            return await _go_image_ask_prompt(update, context, lang)
        return await _go_advanced_options_prompt(update, context, lang)
    if state == _wz()["IGNORE_KEYWORDS"]:
        if context.user_data.get("advanced_options_done"):
            if context.user_data.get("adv_want_categories"):
                return await _go_category_filter_prompt(update, context, lang)
            if context.user_data.get("adv_want_image"):
                return await _go_image_ask_prompt(update, context, lang)
            return await _go_advanced_options_prompt(update, context, lang)
        return await _go_advanced_options_prompt(update, context, lang)
    if state == _wz()["ADVANCED_OPTIONS"]:
        return await _go_template_prompt(update, context, lang)
    if state == _wz()["LINK_PREVIEW"]:
        if context.user_data.get("advanced_options_done") and not context.user_data.get(
            "adv_want_ignore"
        ):
            return await _go_advanced_options_prompt(update, context, lang)
        return await _go_ignore_keywords_prompt(update, context, lang)
    if state == _wz()["DELAY_SEND"]:
        if (
            context.user_data.get("advanced_options_done")
            or context.user_data.get("image_file_id")
            or not template_has_link(
                str(context.user_data.get("message_template") or "")
            )
        ):
            if context.user_data.get("advanced_options_done") and not context.user_data.get(
                "adv_want_ignore"
            ):
                return await _go_advanced_options_prompt(update, context, lang)
            return await _go_ignore_keywords_prompt(update, context, lang)
        return await _go_link_preview_prompt(update, context, lang)
    if state == _wz()["DELETE_AGE_MINUTES"]:
        return await _prompt_delete_old(update, context, lang)
    if state == _wz()["PIN_UNPIN_MINUTES"]:
        if context.user_data.get(
            "delete_previous"
        ) and "delete_previous_after_minutes" not in context.user_data:
            return await _go_delete_age_minutes_prompt(update, context, lang)
        return await _prompt_delete_old(update, context, lang)
    if state == _wz()["DELAY_MINUTES"]:
        return await _go_delay_prompt(update, context, lang)
    if state == _wz()["REPEAT_ALLOW"]:
        after = context.user_data.get("after_delay_state", _wz()["DELAY_SEND"])
        if context.user_data.get("advanced_options_done") and not context.user_data.get(
            "adv_want_delay"
        ):
            if not context.user_data.get("adv_want_ignore"):
                return await _go_advanced_options_prompt(update, context, lang)
            return await _go_ignore_keywords_prompt(update, context, lang)
        if after == _wz()["DELAY_MINUTES"]:
            return await _go_delay_minutes_prompt(update, context, lang)
        return await _go_delay_prompt(update, context, lang)
    if state == _wz()["REPEAT_MUTE_MINUTES"]:
        return await _go_repeat_prompt(update, context, lang)
    if state == _wz()["REPEATS_MINUTES"]:
        return await _go_repeat_prompt(update, context, lang)
    if state == _wz()["SCHEDULE_REMINDER_ASK"]:
        return await _go_repeat_prompt(update, context, lang)
    if state == _wz()["SCHEDULE_REMINDER_MINUTES"]:
        if context.user_data.get("alert_type") == "upcoming":
            # Upcoming skips delay/repeat; back to preview or ignore.
            if (
                context.user_data.get("advanced_options_done")
                or context.user_data.get("image_file_id")
                or not template_has_link(
                    str(context.user_data.get("message_template") or "")
                )
            ):
                return await _go_ignore_keywords_prompt(update, context, lang)
            return await _go_link_preview_prompt(update, context, lang)
        return await _go_schedule_reminder_ask(update, context, lang)
    if state == _wz()["SCHEDULE_CANCEL_TEMPLATE"]:
        return await _go_schedule_reminder_minutes(update, context, lang)
    if state == _wz()["CUSTOM_BUTTONS"]:
        return await _wizard_back_before_dest(update, context, lang)
    if state == _wz()["MULTISTREAM"]:
        if context.user_data.get("adv_want_buttons"):
            return await _go_custom_buttons_step(update, context, lang)
        return await _wizard_back_before_dest(update, context, lang)
    if state == _wz()["DEST_TYPE"]:
        if context.user_data.get("wizard_draft_finish"):
            context.user_data.pop("wizard_draft_finish", None)
            draft_id = int(context.user_data.get("edit_sub_id") or 0)
            return await _reshow_wizard_draft_root(
                update, context, sub_id=draft_id, lang=lang
            )
        if _dest_phase_is_early(context):
            return await _go_alert_type_prompt(update, context, lang)
        db: Database = context.application.bot_data["db"]
        if await prem.advanced_mode_on(
            context.bot, db, update.effective_user.id, channel=_wizard_channel(context)
        ):
            if context.user_data.get("adv_want_buttons"):
                return await _go_custom_buttons_step(update, context, lang)
            return await _wizard_back_before_dest(update, context, lang)
        return await _wizard_back_before_dest(update, context, lang)
    if state == _wz()["DEST_STREAMER_TOPIC"]:
        if context.user_data.get("wizard_draft_screen"):
            context.user_data.pop("wizard_draft_screen", None)
            draft_id = int(context.user_data.get("edit_sub_id") or 0)
            return await _reshow_wizard_draft_root(
                update, context, sub_id=draft_id, lang=lang
            )
        return await _go_dest_prompt(update, context, lang)
    if state == _wz()["DEST_STREAMER_TOPIC_ICON"]:
        if context.user_data.get("wizard_draft_screen"):
            context.user_data.pop("wizard_draft_screen", None)
            draft_id = int(context.user_data.get("edit_sub_id") or 0)
            return await _reshow_wizard_draft_root(
                update, context, sub_id=draft_id, lang=lang
            )
        return await _go_streamer_topic_prompt(update, context, lang)
    if state == _wz()["CHAT_BUTTON_ASK"]:
        return await _wizard_back_before_dest(update, context, lang)
    if state == _wz()["DEST_CHAT"]:
        capture_dest_selection_on_leave(context, update.effective_user.id)
        context.user_data.pop("pending_dest_add", None)
        context.user_data.pop("pending_dest_wait", None)
        return await _go_dest_prompt(update, context, lang)
    if state == _wz()["DELETE_OLD"]:
        dest_type = context.user_data.get("dest_type")
        if dest_type == "dm":
            return await _go_dest_prompt(update, context, lang)
        if dest_type == "discord":
            await update.effective_message.reply_text(
                t("discord_setup", lang),
                reply_markup=_wizard(lang),
            )
            _set_wizard_back(context, _wz()["DEST_CHAT"])
            return _wz()["DEST_CHAT"]
        if dest_type == "max":
            from config import MAX_BOT_USERNAME

            await update.effective_message.reply_text(
                t("max_setup", lang, bot=MAX_BOT_USERNAME),
                reply_markup=_wizard(lang),
            )
            _set_wizard_back(context, _wz()["DEST_CHAT"])
            return _wz()["DEST_CHAT"]
        if dest_type == "vk":
            await update.effective_message.reply_text(
                t("vk_setup", lang),
                reply_markup=_wizard(lang),
            )
            _set_wizard_back(context, _wz()["DEST_CHAT"])
            return _wz()["DEST_CHAT"]
        if dest_type == "webhook":
            await update.effective_message.reply_text(
                webhook_setup_html(lang),
                reply_markup=_wizard(lang),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            _set_wizard_back(context, _wz()["DEST_CHAT"])
            return _wz()["DEST_CHAT"]
        context.user_data["dest_type"] = "chat"
        await update.effective_message.reply_text(
            t("chat_setup", lang),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["DEST_CHAT"])
        return _wz()["DEST_CHAT"]
    if state == _wz()["ADMIN_MSG_TEXT"]:
        if context.user_data.get("admin_msg_type") == "other":
            await update.effective_message.reply_text(
                t("broadcast_audience_prompt", lang),
                reply_markup=admin_other_audience_keyboard(lang),
            )
            _set_wizard_back(context, _wz()["ADMIN_MSG_AUDIENCE"])
            return _wz()["ADMIN_MSG_AUDIENCE"]
        user_id = update.effective_user.id
        await update.effective_message.reply_text(
            t("broadcast_prompt", lang),
            reply_markup=admin_type_keyboard(lang),
        )
        _set_wizard_back(context, _wz()["ADMIN_MSG_TYPE"])
        return _wz()["ADMIN_MSG_TYPE"]
    if state == _wz()["ADMIN_MSG_IDS"]:
        await update.effective_message.reply_text(
            t("broadcast_audience_prompt", lang),
            reply_markup=admin_other_audience_keyboard(lang),
        )
        _set_wizard_back(context, _wz()["ADMIN_MSG_AUDIENCE"])
        return _wz()["ADMIN_MSG_AUDIENCE"]
    if state == _wz()["ADMIN_MSG_AUDIENCE"]:
        await update.effective_message.reply_text(
            t("broadcast_prompt", lang),
            reply_markup=admin_type_keyboard(lang),
        )
        _set_wizard_back(context, _wz()["ADMIN_MSG_TYPE"])
        return _wz()["ADMIN_MSG_TYPE"]
    if state == _wz()["ADMIN_MSG_SCHEDULE"]:
        await update.effective_message.reply_text(
            t("broadcast_text_prompt", lang),
            reply_markup=admin_wizard_menu(lang),
        )
        _set_wizard_back(context, _wz()["ADMIN_MSG_TEXT"])
        return _wz()["ADMIN_MSG_TEXT"]
    if state == _wz()["WATCH_FILTERS"]:
        return await _go_watch_categories_prompt(update, context, lang)
    if state == _wz()["WATCH_TAGS"]:
        return await _go_watch_filters_prompt(update, context, lang)
    if state == _wz()["WATCH_VIEWERS"]:
        if context.user_data.get("watch_want_tags"):
            return await _go_watch_tags_prompt(update, context, lang)
        return await _go_watch_filters_prompt(update, context, lang)
    if state == _wz()["WATCH_LANGUAGE"]:
        if context.user_data.get("watch_want_viewers"):
            return await _go_watch_viewers_prompt(update, context, lang)
        if context.user_data.get("watch_want_tags"):
            return await _go_watch_tags_prompt(update, context, lang)
        return await _go_watch_filters_prompt(update, context, lang)
    if state == _wz()["WATCH_DELIVERY"]:
        # Back from delivery → last filter detail or filters screen.
        if context.user_data.get("watch_want_language"):
            return await _go_watch_language_prompt(update, context, lang)
        if context.user_data.get("watch_want_viewers"):
            return await _go_watch_viewers_prompt(update, context, lang)
        if context.user_data.get("watch_want_tags"):
            return await _go_watch_tags_prompt(update, context, lang)
        return await _go_watch_filters_prompt(update, context, lang)
    if context.user_data.get("sb_edit_mode") in ("text", "schedule"):
        context.user_data.clear()
        await update.effective_message.reply_text(
            t("menu_broadcast", lang),
            reply_markup=broadcast_menu_inline(lang),
        )
        return ConversationHandler.END
    return ConversationHandler.END

def _set_wizard_back(context: ContextTypes.DEFAULT_TYPE, state: int) -> None:
    context.user_data["wizard_back_state"] = state


async def _send_test(*args, **kwargs):
    from handlers.delivery import _send_test as _impl

    return await _impl(*args, **kwargs)


async def _user_may_publish_to_chat(
    bot, db, chat_id: int, user_id: int
) -> bool | None:
    """Admin/owner, or a user the chat admin allowed in Team work."""
    can_manage = await _user_can_manage_chat(bot, chat_id, user_id)
    if can_manage is True:
        return True
    if db is not None and db.is_chat_publisher(int(chat_id), int(user_id)) is True:
        return True
    return can_manage


async def _user_can_manage_chat(bot, chat_id: int, user_id: int) -> bool | None:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except (BadRequest, Forbidden) as exc:
        if _membership_check_blocked(exc):
            logger.warning(
                "Cannot verify membership of %s in %s (bot needs admin rights): %s",
                user_id,
                chat_id,
                exc,
            )
            return None
        logger.warning(
            "Cannot verify membership of %s in %s: %s", user_id, chat_id, exc
        )
        return False
    return member.status in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    )

def _unfinished_drafts(db: Database, user_id: int) -> list:
    return [
        s
        for s in _subs_for_owner(db, user_id)
        if (not s.enabled)
        and (not s.is_demo)
        and ((not s.destination_ready()) or getattr(s, "wizard_draft", False))
    ]


async def start_new_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await retire_setup_ui(context.bot, context)
    context.user_data.clear()
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    # One-shot unfinished-draft DM ~24h after the first wizard open.
    due = int(datetime.now(timezone.utc).timestamp()) + WIZARD_DRAFT_REMIND_AFTER_SEC
    if db.schedule_wizard_draft_remind_once(user_id, due):
        analytics.capture(
            user_id,
            "wizard_draft_remind_scheduled",
            {"due_at": due, "after_sec": WIZARD_DRAFT_REMIND_AFTER_SEC},
        )

    if len(_subs_for_owner(db, user_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        if update.callback_query:
            await context.bot.send_message(
                reply_chat_id(update),
                t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER),
                reply_markup=_menu(lang, user_id),
            )
        else:
            await update.effective_message.reply_text(
                t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER),
                reply_markup=_menu(lang, user_id),
            )
        return ConversationHandler.END
    drafts = _unfinished_drafts(db, user_id)
    if drafts:
        draft = max(drafts, key=lambda s: int(s.id))
        context.user_data["draft_resume_sub_id"] = draft.id
        if update.callback_query:
            await context.bot.send_message(
                reply_chat_id(update),
                t("draft_resume_prompt", lang),
                reply_markup=draft_resume_keyboard(lang, draft.id),
            )
        else:
            await update.effective_message.reply_text(
                t("draft_resume_prompt", lang),
                reply_markup=draft_resume_keyboard(lang, draft.id),
            )
        _set_wizard_back(context, _wz()["DRAFT_RESUME"])
        return _wz()["DRAFT_RESUME"]
    # Active-limit gate is at finish (promo channel marfapr is always enableable).
    return await _go_alert_type_prompt(update, context, lang)


async def receive_draft_resume(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = (query.data or "").split(":")
    if len(parts) >= 2 and parts[1] == "edit":
        sub_id = int(parts[2])
        db: Database = context.application.bot_data["db"]
        sub = db.get_subscription(sub_id, query.from_user.id)
        context.user_data.clear()
        if not sub:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=sub.twitch_username
        )
        chat_id = reply_chat_id(update)
        if getattr(sub, "wizard_draft", False):
            try:
                await retire_setup_card(context.bot, query, context)
            except BadRequest:
                pass
            return await show_wizard_draft_editor(
                update, context, sub_id=sub_id, lang=lang
            )
        await context.bot.send_message(
            chat_id,
            t("menu_subs", lang),
            reply_markup=_menu(lang, query.from_user.id),
        )
        await context.bot.send_message(
            chat_id,
            _edit_menu_text(
                lang,
                sub_id=sub_num,
                username=sub.twitch_username,
                show_advanced=show_adv,
            ),
            reply_markup=_edit_options_for_sub(sub, lang, show_advanced=show_adv, db=db),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return ConversationHandler.END
    context.user_data.clear()
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    return await _go_alert_type_prompt(update, context, lang)


def _in_main_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    conv = context.application.bot_data.get("main_conv")
    if conv is None:
        return False
    try:
        key = conv._get_key(update)
    except Exception:
        return False
    return key is not None and key in conv._conversations


def subscription_setup_states() -> frozenset[int]:
    """Conversation states for create/edit subscription wizard (not watch/schedule/…)."""
    from bot import (
        ADVANCED_OPTIONS,
        AI_SUB_CONFIRM,
        AI_SUB_PROMPT,
        ALERT_TYPE,
        CATEGORY_FILTER,
        CHANNEL,
        CHANNEL_DUP,
        CHAT_BUTTON_ASK,
        CUSTOM_BUTTONS,
        DELAY_MINUTES,
        DELAY_SEND,
        DELETE_FAIL_NOTIFY,
        DELETE_OLD,
        DEST_CHAT,
        DEST_STREAMER_TOPIC,
        DEST_STREAMER_TOPIC_ICON,
        DEST_TYPE,
        DRAFT_RESUME,
        EDIT_CATEGORY_FILTER,
        EDIT_CUSTOM_BUTTONS,
        EDIT_DELAY,
        EDIT_DELETE_AGE,
        EDIT_IGNORE_KEYWORDS,
        EDIT_MULTISTREAM,
        EDIT_OVERLAP,
        EDIT_PIN_UNPIN,
        EDIT_REPEAT,
        EDIT_REPEATS,
        EDIT_COLLAB,
        EDIT_COLLAB_NOTIFY,
        EDIT_SCHEDULE_CANCEL,
        EDIT_SCHEDULE_REMINDER,
        EDIT_TEMPLATE,
        IGNORE_KEYWORDS,
        IMAGE_ASK,
        IMAGE_POSITION,
        IMAGE_UPLOAD,
        LINK_PREVIEW,
        MANUAL_TEMPLATE_CONFIRM,
        MULTISTREAM,
        OVERLAP_OPTIONS,
        PREMIUM_GATE,
        REPEAT_ALLOW,
        REPEAT_MUTE_MINUTES,
        REPEATS_MINUTES,
        SCHEDULE_CANCEL_TEMPLATE,
        SCHEDULE_LIVE_ASK,
        SCHEDULE_REMINDER_ASK,
        SCHEDULE_REMINDER_MINUTES,
        TEMPLATE,
        TEMPLATE_LINK,
        MANUAL_TEMPLATE_CONFIRM,
        TEMPLATE_TYPO_CONFIRM,
        TOP_DONATIONS_TEMPLATE,
        COLLAB_TEMPLATE,
        COLLAB_NOTIFY_MODE,
        DELETE_AGE_MINUTES,
        PIN_UNPIN_MINUTES,
    )

    return frozenset(
        {
            ADVANCED_OPTIONS,
            AI_SUB_CONFIRM,
            AI_SUB_PROMPT,
            ALERT_TYPE,
            CATEGORY_FILTER,
            CHANNEL,
            CHANNEL_DUP,
            CHAT_BUTTON_ASK,
            COLLAB_TEMPLATE,
            COLLAB_NOTIFY_MODE,
            CUSTOM_BUTTONS,
            DELAY_MINUTES,
            DELAY_SEND,
            DELETE_FAIL_NOTIFY,
            DELETE_OLD,
            DEST_CHAT,
            DEST_STREAMER_TOPIC,
            DEST_STREAMER_TOPIC_ICON,
            DEST_TYPE,
            DRAFT_RESUME,
            EDIT_CATEGORY_FILTER,
            EDIT_COLLAB,
            EDIT_COLLAB_NOTIFY,
            EDIT_CUSTOM_BUTTONS,
            EDIT_DELAY,
            EDIT_DELETE_AGE,
            EDIT_IGNORE_KEYWORDS,
            EDIT_MULTISTREAM,
            EDIT_OVERLAP,
            EDIT_PIN_UNPIN,
            EDIT_REPEAT,
            EDIT_REPEATS,
            EDIT_SCHEDULE_CANCEL,
            EDIT_SCHEDULE_REMINDER,
            EDIT_TEMPLATE,
            IGNORE_KEYWORDS,
            IMAGE_ASK,
            IMAGE_POSITION,
            IMAGE_UPLOAD,
            LINK_PREVIEW,
            MULTISTREAM,
            OVERLAP_OPTIONS,
            PREMIUM_GATE,
            REPEAT_ALLOW,
            REPEAT_MUTE_MINUTES,
            REPEATS_MINUTES,
            SCHEDULE_CANCEL_TEMPLATE,
            SCHEDULE_LIVE_ASK,
            SCHEDULE_REMINDER_ASK,
            SCHEDULE_REMINDER_MINUTES,
            TEMPLATE,
            TEMPLATE_LINK,
            MANUAL_TEMPLATE_CONFIRM,
            TEMPLATE_TYPO_CONFIRM,
            TOP_DONATIONS_TEMPLATE,
            DELETE_AGE_MINUTES,
            PIN_UNPIN_MINUTES,
        }
    )


PENDING_MENU_AFTER_CANCEL = "pending_menu_after_cancel"
DEST_EDIT_SNAPSHOT = "dest_edit_snapshot"


def restore_dest_edit_snapshot(db, owner_id: int, snapshot: object) -> None:
    """Roll a cancelled destination edit back to the previous destination/state."""
    if not isinstance(snapshot, dict):
        return
    try:
        sub_id = int(snapshot.get("sub_id") or 0)
    except (TypeError, ValueError):
        return
    if sub_id <= 0:
        return
    sub = db.get_subscription(sub_id, owner_id)
    if sub is None:
        return
    thread_id = snapshot.get("thread_id")
    if (
        str(sub.dest_type or "") != str(snapshot.get("dest_type") or "")
        or int(sub.chat_id or 0) != int(snapshot.get("chat_id") or 0)
        or (sub.thread_id if sub.thread_id is not None else None)
        != (thread_id if thread_id is not None else None)
    ):
        db.update_subscription(
            sub_id,
            owner_id,
            dest_type=str(snapshot.get("dest_type") or ""),
            chat_id=int(snapshot.get("chat_id") or 0),
            thread_id=thread_id,
        )
        sub = db.get_subscription(sub_id, owner_id) or sub
    if bool(snapshot.get("enabled")) and not sub.enabled:
        db.clear_delivery_paused(sub_id, enabled=True)

# Reply/command menus that can resume after Cancel during create/edit wizard.
_PENDING_MENU_KEYS = (
    "list",
    "manage",
    "cart",
    "alert_history",
    "settings",
    "other",
    "feedback",
    "import_twitch",
    "premium",
    "admin",
    "sync_subs",
    "partner",
    "bot_settings",
    "sys_notifications",
    "auth_tokens",
    "topics_support",
    "whisper_alerts",
    "follow_monitor",
    "ai_clips",
    "channel_stats",
    "audio_watch",
    "chat",
    "watch",
    "game_info",
    "create_schedule",
    "language",
    "ignored_words",
    "pause_notifications",
    "edit",
    "delete",
    "broadcast",
    "scheduled_broadcasts",
    "sent_broadcasts",
    "stats",
)


def is_subscription_setup_active(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """True when the main conversation is on a create/edit subscription step."""
    conv = context.application.bot_data.get("main_conv")
    if conv is None:
        return False
    try:
        key = conv._get_key(update)
    except Exception:
        return False
    if key is None:
        return False
    return conv._conversations.get(key) in subscription_setup_states()


def menu_key_from_text(text: str) -> str | None:
    """Map a reply-keyboard label to a stable menu key (or None)."""
    raw = (text or "").strip()
    if not raw:
        return None
    for key in _PENDING_MENU_KEYS:
        if raw in all_btn_texts(key):
            return key
    return None


async def reject_menu_during_subscription_setup(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    menu_key: str | None = None,
) -> bool:
    """Block other menus while create/edit wizard is active; keep session intact.

    Remembers ``menu_key`` so Cancel / /cancel can open that menu after ending
    the wizard. Returns True when the update was rejected (caller should stop).
    """
    if not is_subscription_setup_active(update, context):
        return False
    user_id = update.effective_user.id if update.effective_user else 0
    lang = _user_lang(context, user_id)
    if not menu_key and update.effective_message and not update.callback_query:
        menu_key = menu_key_from_text(update.effective_message.text or "")
    if menu_key in _PENDING_MENU_KEYS:
        context.user_data[PENDING_MENU_AFTER_CANCEL] = menu_key
    text = t("finish_setup_first", lang)
    cancel_markup = wizard_nav_inline(lang, back=False)
    if update.callback_query:
        try:
            await update.callback_query.answer(text, show_alert=True)
        except BadRequest:
            pass
        await context.bot.send_message(
            reply_chat_id(update),
            text,
            reply_markup=cancel_markup,
        )
        return True
    message = update.effective_message
    if message is not None:
        await message.reply_text(text, reply_markup=cancel_markup)
    return True


async def open_pending_menu_after_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE, menu_key: str
) -> int | None:
    """Run the menu the user tried to open mid-wizard. Return new conv state or None."""
    # Import locally to avoid circular imports at module load.
    if menu_key in ("list", "manage"):
        from handlers.subscriptions import list_subscriptions

        await list_subscriptions(update, context)
        return None
    if menu_key == "cart":
        from handlers.subscriptions import open_cart_menu

        await open_cart_menu(update, context)
        return None
    if menu_key == "alert_history":
        from handlers.alert_history import show_alert_history

        await show_alert_history(update, context)
        return None
    if menu_key in ("settings", "back_settings"):
        from handlers.settings import open_settings_menu

        await open_settings_menu(update, context)
        return None
    if menu_key == "other":
        from handlers.settings import open_other_menu

        await open_other_menu(update, context)
        return None
    if menu_key == "feedback":
        from bot import report_problem

        await report_problem(update, context)
        return None
    if menu_key == "import_twitch":
        from handlers.subscriptions import start_twitch_import

        await start_twitch_import(update, context)
        return None
    if menu_key == "premium":
        from bot import open_premium_from_settings

        await open_premium_from_settings(update, context)
        return None
    if menu_key == "admin":
        from bot import open_admin_menu

        await open_admin_menu(update, context)
        return None
    if menu_key == "sync_subs":
        from handlers.subscriptions import open_sync_settings

        await open_sync_settings(update, context)
        return None
    if menu_key == "partner":
        from handlers.partner import open_partner_menu

        await open_partner_menu(update, context)
        return None
    if menu_key in ("bot_settings", "back_bot_settings"):
        from handlers.settings import open_bot_settings_menu

        await open_bot_settings_menu(update, context)
        return None
    if menu_key == "sys_notifications":
        from handlers.settings import open_sys_notifications_menu

        await open_sys_notifications_menu(update, context)
        return None
    if menu_key == "auth_tokens":
        from handlers.settings import open_auth_tokens_menu

        await open_auth_tokens_menu(update, context)
        return None
    if menu_key == "topics_support":
        from handlers.settings import open_topics_support_menu

        await open_topics_support_menu(update, context)
        return None
    if menu_key == "whisper_alerts":
        from handlers.settings import open_whisper_alerts_menu

        await open_whisper_alerts_menu(update, context)
        return None
    if menu_key == "follow_monitor":
        from handlers.follow_monitor import open_follow_monitor_menu

        await open_follow_monitor_menu(update, context)
        return None
    if menu_key == "ai_clips":
        from handlers.ai_clips import start_ai_clips

        await start_ai_clips(update, context)
        return None
    if menu_key == "channel_stats":
        from handlers.channel_stats import start_channel_stats

        await start_channel_stats(update, context)
        return None
    if menu_key == "audio_watch":
        from handlers.audio_watch import open_audio_watch

        await open_audio_watch(update, context)
        return None
    if menu_key == "chat":
        from handlers.settings import open_stream_chat

        await open_stream_chat(update, context)
        return None
    if menu_key == "watch":
        from handlers.watch import start_watch_lucky

        return await start_watch_lucky(update, context)
    if menu_key == "game_info":
        from handlers.game_info import start_game_info

        return await start_game_info(update, context)
    if menu_key == "create_schedule":
        from handlers.stream_schedule import start_stream_schedule

        return await start_stream_schedule(update, context)
    if menu_key == "language":
        from handlers.settings import start_language_change

        return await start_language_change(update, context)
    if menu_key == "ignored_words":
        from handlers.settings import start_ignored_words

        return await start_ignored_words(update, context)
    if menu_key == "pause_notifications":
        from handlers.subscriptions import start_pause_notifications

        return await start_pause_notifications(update, context)
    if menu_key == "edit":
        from handlers.subscriptions import edit_menu

        await edit_menu(update, context)
        return None
    if menu_key == "delete":
        from handlers.subscriptions import delete_menu

        await delete_menu(update, context)
        return None
    if menu_key == "broadcast":
        from handlers.broadcast import open_broadcast_menu

        await open_broadcast_menu(update, context)
        return None
    if menu_key == "scheduled_broadcasts":
        from handlers.broadcast import admin_scheduled_list

        await admin_scheduled_list(update, context)
        return None
    if menu_key == "sent_broadcasts":
        from handlers.broadcast import admin_sent_list

        await admin_sent_list(update, context)
        return None
    if menu_key == "stats":
        from handlers.admin_stats import admin_show_stats

        await admin_show_stats(update, context)
        return None
    return None


async def _notify_wizard_session_lost(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str, user_id: int
) -> None:
    """User-facing notice when finish runs without create payload (menu wiped state)."""
    await context.bot.send_message(
        reply_chat_id(update),
        t("wizard_session_lost", lang),
        reply_markup=_menu(lang, user_id),
    )


def _twitch_link_offer_keyboard(lang: str, username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("twitch_link_start", lang),
                    callback_data=f"twitch_link:start:{username}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("twitch_link_decline", lang),
                    callback_data="twitch_link:decline",
                )
            ],
        ]
    )


async def offer_twitch_link_wizard(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Outside create/edit (and other) wizards: offer to start alert creation."""
    if not is_private_chat(update):
        return
    # Same update just finished edit/create (ConversationHandler.END) — do not re-offer.
    if context.chat_data.get("_skip_twitch_link_offer_update_id") == update.update_id:
        context.chat_data.pop("_skip_twitch_link_offer_update_id", None)
        return
    text = (update.effective_message.text or "").strip()
    if not text or is_menu_button(text) or text in all_wizard_nav_buttons():
        return
    if context.user_data.get("sb_edit_mode"):
        return
    # Paste a bare Twitch URL → offer; a template that *contains* a URL must not.
    if not TwitchClient.is_standalone_twitch_url(text):
        return
    if _in_main_conversation(update, context):
        return

    twitch: TwitchClient = context.application.bot_data["twitch"]
    team_name = twitch.parse_team_name(text)
    username = twitch.parse_username(text) if not team_name else None
    if not team_name and not username:
        return

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    offer_key = f"team/{team_name}" if team_name else username
    analytics.capture(
        user_id,
        "twitch_link_wizard_offered",
        {
            "twitch_username": offer_key,
            "is_team": bool(team_name),
        },
    )
    await update.effective_message.reply_text(
        t("twitch_link_offer", lang, username=offer_key),
        reply_markup=_twitch_link_offer_keyboard(lang, offer_key),
    )


async def on_twitch_link_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = (query.data or "").split(":")
    username = parts[2].lower() if len(parts) >= 3 else ""
    twitch: TwitchClient = context.application.bot_data["twitch"]
    is_team = username.startswith("team/")
    team_slug = username[5:] if is_team else ""
    if is_team:
        if not team_slug or not TwitchClient.parse_team_name(
            f"https://www.twitch.tv/team/{team_slug}"
        ):
            await query.edit_message_text(t("channel_not_parsed", lang))
            return ConversationHandler.END
    elif not username or not twitch.parse_username(username):
        await query.edit_message_text(t("channel_not_parsed", lang))
        return ConversationHandler.END

    await retire_setup_card(context.bot, query, context)
    analytics.capture(
        query.from_user.id,
        "twitch_link_wizard_started",
        {"twitch_username": username, "is_team": is_team},
    )
    state = await start_new_subscription(update, context)
    if state != ConversationHandler.END:
        if is_team:
            context.user_data["pending_twitch_team"] = team_slug
        else:
            context.user_data["pending_twitch_channel"] = username
    return state


async def on_twitch_link_decline(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    await query.edit_message_text(t("twitch_link_declined", lang))


async def receive_alert_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    kind = query.data.split(":", 1)[1]
    if kind not in (
        "live",
        "category",
        "upcoming",
        "end",
        "drops",
        "game",
        "release",
        "giveaways",
    ):
        return _wz()["ALERT_TYPE"]
    if kind == "game":
        await retire_setup_card(context.bot, query, context)
        context.user_data["alert_type_intro"] = "game"
        from handlers.watch import start_what_to_watch

        return await start_what_to_watch(update, context)
    if kind == "release":
        from handlers.release_watch import start_release_wizard

        return await start_release_wizard(update, context)
    if kind == "giveaways":
        from handlers.giveaways import open_giveaways_hub

        await retire_setup_card(context.bot, query, context)
        return await open_giveaways_hub(update, context)
    if kind == "drops":
        from handlers.drops import drops_feature_available

        db: Database = context.application.bot_data["db"]
        if not drops_feature_available(db, query.from_user.id):
            await query.edit_message_text(t("drops_beta_required", lang))
            return ConversationHandler.END
    # Non-live types: Premium gate after channel/game is known (promo channel unlocks).
    context.user_data["alert_type"] = kind
    context.user_data["notify_on_end"] = kind == "end"
    context.user_data["notify_on_category_change"] = kind == "category"
    context.user_data["notify_on_drops"] = kind == "drops"
    context.user_data["delete_other_alerts"] = False
    if kind in ("live", "end", "category"):
        context.user_data["skip_schedule_check"] = True
        context.user_data["notify_on_live"] = kind == "live"
        if kind in ("end", "category"):
            context.user_data["notify_on_live"] = False
    elif kind == "drops":
        context.user_data["skip_schedule_check"] = True
        context.user_data["notify_on_live"] = False
        context.user_data["notify_on_end"] = False
        context.user_data["notify_on_category_change"] = False
    else:
        context.user_data.pop("skip_schedule_check", None)
        context.user_data["notify_on_live"] = False
        context.user_data["notify_on_end"] = False
    await retire_setup_card(context.bot, query, context)
    if kind == "drops":
        return await _go_drops_catalog_step(update, context, lang)
    if kind in ("live", "end", "category", "upcoming"):
        if await _wizard_skip_early_dest(context, query.from_user.id):
            return await _go_channel_prompt(update, context, lang)
        return await _prompt_dest_step(update, context, lang, phase="early")
    return await _go_channel_prompt(update, context, lang)


async def _go_drops_catalog_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    from handlers.drops import (
        drops_feature_available,
        send_drops_catalog,
    )

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    user_id = update.effective_user.id
    chat_id = reply_chat_id(update)
    if not drops_feature_available(db, user_id):
        await context.bot.send_message(
            chat_id,
            t("drops_beta_required", lang),
            reply_markup=_menu(lang, user_id),
        )
        context.user_data.clear()
        return ConversationHandler.END
    if not await prem.has_feature(context.bot, db, user_id, "alert_types"):
        return await _show_premium_gate(
            update, context, feature="alert_types", first_step=True
        )
    wizard_kb = _wizard(lang, back=True)
    _set_wizard_back(context, _wz()["CHANNEL"])
    await send_drops_catalog(
        context.bot,
        db,
        twitch,
        user_id,
        lang,
        bot_data=context.application.bot_data,
        user_data=context.user_data,
        reply_markup_extra=wizard_kb,
    )
    return _wz()["CHANNEL"]


async def _apply_drops_game(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    game: dict[str, Any],
) -> int:
    from config import MAX_SUBSCRIPTIONS_PER_OWNER
    from handlers.drops import create_drops_game_subscription

    game_id = str(game.get("id") or game.get("game_id") or "")
    game_name = str(
        game.get("name")
        or game.get("game_name")
        or game_id
    )
    campaign_name = str(game.get("campaign_name") or game.get("name") or "")
    if not game_id:
        await update.effective_message.reply_text(t("drops_catalog_fetch_failed", lang))
        return _wz()["CHANNEL"]
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    sub, key = await create_drops_game_subscription(
        context.bot,
        db,
        user_id,
        lang,
        game_id=game_id,
        game_name=game_name,
        campaign_name=campaign_name,
        twitch=context.application.bot_data["twitch"],
        campaign=game,
    )
    drop = campaign_name or game_name
    from i18n import alert_dup_keyboard

    markup = _menu(lang, user_id)
    if key == "drops_already_subscribed" and sub is not None:
        context.user_data.clear()
        context.user_data["alert_dup_force"] = {
            "kind": "drops",
            "game_id": game_id,
            "game_name": game_name,
            "campaign_name": campaign_name,
            "campaign": game,
        }
        markup = alert_dup_keyboard(lang, sub.id)
        await update.effective_message.reply_text(
            t(
                key,
                lang,
                game=game_name or drop,
                drop=drop or game_name,
                limit=MAX_SUBSCRIPTIONS_PER_OWNER,
            ),
            reply_markup=markup,
        )
        return ConversationHandler.END
    await update.effective_message.reply_text(
        t(
            key,
            lang,
            game=game_name or drop,
            drop=drop or game_name,
            limit=MAX_SUBSCRIPTIONS_PER_OWNER,
        ),
        reply_markup=markup,
    )
    context.user_data.clear()
    return ConversationHandler.END


async def receive_drops_game_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    raw = (query.data or "").split(":")
    if len(raw) < 2 or raw[0] != "drops_camp":
        return _wz()["CHANNEL"]
    action = raw[1]
    if action == "cancel":
        await retire_setup_card(context.bot, query, context)
        return await cancel(update, context)
    if action == "noop":
        return _wz()["CHANNEL"]
    if action == "page" and len(raw) == 3:
        try:
            page = int(raw[2])
        except ValueError:
            return _wz()["CHANNEL"]
        cands = context.user_data.get("drops_catalog_candidates") or []
        if not cands:
            cands = (
                context.application.bot_data.get("drops_catalog_by_user") or {}
            ).get(query.from_user.id) or []
        db: Database = context.application.bot_data["db"]
        auth = db.get_drops_auth(query.from_user.id)
        digest_on = bool(auth and auth.digest_enabled)
        context.user_data["drops_catalog_page"] = page
        from handlers.drops import _DROPS_CATALOG_PAGE_SIZE
        from i18n import drops_catalog_keyboard

        try:
            await query.edit_message_reply_markup(
                reply_markup=drops_catalog_keyboard(
                    lang,
                    cands,
                    digest_enabled=digest_on,
                    page=page,
                    page_size=_DROPS_CATALOG_PAGE_SIZE,
                )
            )
        except Exception:
            pass
        return _wz()["CHANNEL"]
    if action != "pick" or len(raw) != 3:
        return _wz()["CHANNEL"]
    try:
        idx = int(raw[2])
    except ValueError:
        return _wz()["CHANNEL"]
    cands = context.user_data.get("drops_catalog_candidates") or []
    if not cands:
        cands = (
            context.application.bot_data.get("drops_catalog_by_user") or {}
        ).get(query.from_user.id) or []
    if idx < 0 or idx >= len(cands):
        return _wz()["CHANNEL"]
    camp = cands[idx]
    await retire_setup_card(context.bot, query, context)
    return await _apply_drops_game(
        update,
        context,
        lang,
        {
            "id": str(camp.get("game_id") or ""),
            "name": str(camp.get("game_name") or camp.get("name") or ""),
            "campaign_name": str(camp.get("name") or ""),
            "game_id": str(camp.get("game_id") or ""),
            "game_name": str(camp.get("game_name") or ""),
        },
    )


async def start_drops_from_digest(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Entry from digest alert: open Drops catalog wizard."""
    query = update.callback_query
    if query:
        await query.answer()
    context.user_data.clear()
    context.user_data["alert_type"] = "drops"
    lang = _user_lang(context, update.effective_user.id)
    return await _go_drops_catalog_step(update, context, lang)


async def receive_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    text = context.user_data.pop("_channel_text_override", None) or (
        update.effective_message.text or ""
    )
    if is_menu_button(text):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["CHANNEL"]

    if context.user_data.get("alert_type") == "drops":
        return _wz()["CHANNEL"]

    twitch: TwitchClient = context.application.bot_data["twitch"]
    alert_kind = context.user_data.get("alert_type") or "live"
    team_name = twitch.parse_team_name(text)
    if team_name:
        if alert_kind == "upcoming":
            await update.effective_message.reply_text(
                t("channel_team_no_upcoming", lang)
            )
            return _wz()["CHANNEL"]
        if alert_kind not in ("live", "category", "end"):
            await update.effective_message.reply_text(
                t("channel_team_live_types_only", lang)
            )
            return _wz()["CHANNEL"]
        try:
            team = await asyncio.to_thread(twitch.get_team, team_name)
        except requests.RequestException as exc:
            logger.warning("Twitch team lookup failed for %s: %s", team_name, exc)
            await update.effective_message.reply_text(t("channel_lookup_failed", lang))
            return _wz()["CHANNEL"]
        if not team or not team.get("id"):
            await update.effective_message.reply_text(
                t("channel_team_not_found", lang, team=team_name)
            )
            return _wz()["CHANNEL"]
        if alert_kind != "live" and not await prem.has_feature(
            context.bot,
            context.application.bot_data["db"],
            update.effective_user.id,
            "alert_types",
            channel=str(team.get("team_name") or team_name),
        ):
            return await _show_premium_gate(
                update, context, feature="alert_type", first_step=True
            )
        team_slug = str(team.get("team_name") or team_name).strip().lower()
        display = str(team.get("team_display_name") or team_slug).strip() or team_slug
        context.user_data.pop("external_stream", None)
        context.user_data["stream_platform"] = "twitch_team"
        context.user_data["stream_url"] = twitch.team_page_url(team_slug)
        context.user_data["twitch_username"] = team_slug
        context.user_data["twitch_user_id"] = twitch.team_subscription_user_id(
            str(team["id"])
        )
        context.user_data["twitch_display_name"] = display
        context.user_data["twitch_team_display_name"] = display
        context.user_data["channel_input_was_url"] = True
        if alert_kind == "live":
            context.user_data["notify_on_live"] = True
            context.user_data["notify_on_end"] = False
            context.user_data["notify_on_category_change"] = False
        db: Database = context.application.bot_data["db"]
        owner_id = update.effective_user.id
        from handlers.subscriptions import _existing_sub_for_twitch

        existing = _existing_sub_for_twitch(
            db,
            owner_id,
            context.user_data["twitch_user_id"],
            alert_type=alert_kind,
        )
        if existing:
            await update.effective_message.reply_text(
                t("channel_dup_prompt", lang),
                reply_markup=channel_dup_keyboard(lang, existing.id),
            )
            context.user_data["dup_sub_id"] = existing.id
            _set_wizard_back(context, _wz()["CHANNEL_DUP"])
            return _wz()["CHANNEL_DUP"]
        return await _go_template_prompt(update, context, lang)

    username = twitch.parse_username(text)

    if not username:
        import stream_platforms as sp

        if sp.looks_like_external_stream_url(text):
            if alert_kind != "live":
                await update.effective_message.reply_text(
                    t("channel_external_live_only", lang)
                )
                return _wz()["CHANNEL"]
            try:
                ext = await asyncio.to_thread(sp.parse_external_stream_url, text)
            except Exception:
                logger.exception("External channel parse failed")
                ext = None
            if ext is None:
                await update.effective_message.reply_text(
                    t("channel_external_not_parsed", lang)
                )
                return _wz()["CHANNEL"]
            synthetic_id = sp.external_user_id(ext.platform, ext.channel_id)
            display = (ext.label or ext.channel_id or "").strip() or ext.channel_id
            context.user_data["external_stream"] = True
            context.user_data["stream_platform"] = ext.platform
            context.user_data["stream_url"] = ext.url
            context.user_data["twitch_username"] = display
            context.user_data["twitch_user_id"] = synthetic_id
            context.user_data["twitch_display_name"] = display
            context.user_data["channel_input_was_url"] = True
            context.user_data["notify_on_live"] = True
            context.user_data["notify_on_end"] = False
            context.user_data["notify_on_category_change"] = False
            db: Database = context.application.bot_data["db"]
            owner_id = update.effective_user.id
            from handlers.subscriptions import _existing_sub_for_twitch

            existing = _existing_sub_for_twitch(
                db, owner_id, synthetic_id, alert_type="live"
            )
            if existing:
                await update.effective_message.reply_text(
                    t("channel_dup_prompt", lang),
                    reply_markup=channel_dup_keyboard(lang, existing.id),
                )
                context.user_data["dup_sub_id"] = existing.id
                _set_wizard_back(context, _wz()["CHANNEL_DUP"])
                return _wz()["CHANNEL_DUP"]
            return await _go_template_prompt(update, context, lang)

        await update.effective_message.reply_text(t("channel_not_parsed", lang))
        return _wz()["CHANNEL"]

    context.user_data.pop("external_stream", None)
    context.user_data["stream_platform"] = "twitch"
    context.user_data["stream_url"] = ""

    try:
        user = await asyncio.to_thread(twitch.get_user, username)
    except requests.RequestException as exc:
        logger.warning("Twitch channel lookup failed for %s: %s", username, exc)
        analytics.capture(
            update.effective_user.id,
            "wizard_channel_lookup_failed",
            {"twitch_username": username},
        )
        await update.effective_message.reply_text(t("channel_lookup_failed", lang))
        return _wz()["CHANNEL"]
    if not user:
        await update.effective_message.reply_text(
            t("channel_not_found", lang, username=username)
        )
        return _wz()["CHANNEL"]

    context.user_data["twitch_username"] = user["login"]
    context.user_data["twitch_user_id"] = user["id"]
    context.user_data["twitch_display_name"] = user.get("display_name") or user["login"]
    context.user_data["channel_input_was_url"] = twitch.is_twitch_url(text)

    db = context.application.bot_data["db"]
    if alert_kind != "live" and not await prem.has_feature(
        context.bot,
        db,
        update.effective_user.id,
        "alert_types",
        channel=user["login"],
    ):
        return await _show_premium_gate(
            update, context, feature="alert_type", first_step=True
        )

    if context.user_data.get("alert_type") == "upcoming":
        has_schedule = False
        try:
            has_schedule = await asyncio.to_thread(
                twitch.has_channel_schedule, user["id"]
            )
        except Exception:
            logger.exception("Twitch schedule check failed for %s", user["id"])
        if not has_schedule:
            await update.effective_message.reply_text(t("alert_type_no_schedule", lang))
            return _wz()["CHANNEL"]

    owner_id = update.effective_user.id
    from handlers.subscriptions import _existing_sub_for_twitch

    existing = _existing_sub_for_twitch(
        db, owner_id, user["id"], alert_type=alert_kind
    )
    if existing:
        await update.effective_message.reply_text(
            t("channel_dup_prompt", lang),
            reply_markup=channel_dup_keyboard(lang, existing.id),
        )
        context.user_data["dup_sub_id"] = existing.id
        _set_wizard_back(context, _wz()["CHANNEL_DUP"])
        return _wz()["CHANNEL_DUP"]

    return await _after_channel_resolved(update, context, lang)


async def _after_channel_resolved(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After Twitch channel is set: go to the template step."""
    return await _go_template_prompt(update, context, lang)


async def receive_channel_dup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = query.data.split(":")
    if parts[1] == "edit":
        sub_id = int(parts[2])
        db: Database = context.application.bot_data["db"]
        sub = db.get_subscription(sub_id, query.from_user.id)
        context.user_data.clear()
        if not sub:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=sub.twitch_username
        )
        chat_id = reply_chat_id(update)
        await context.bot.send_message(
            chat_id,
            t("menu_subs", lang),
            reply_markup=_menu(lang, query.from_user.id),
        )
        await context.bot.send_message(
            chat_id,
            _edit_menu_text(
                lang,
                sub_id=sub_num,
                username=sub.twitch_username,
                show_advanced=show_adv,
            ),
            reply_markup=_edit_options_for_sub(sub, lang, show_advanced=show_adv, db=db),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return ConversationHandler.END

    await retire_setup_card(context.bot, query, context)
    return await _after_channel_resolved(update, context, lang)

async def receive_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    plain = (update.effective_message.text or "").strip()
    if is_menu_button(plain):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["TEMPLATE"]
    if not plain:
        await update.effective_message.reply_text(t("template_empty", lang))
        return _wz()["TEMPLATE"]
    template = message_text_for_template(update.effective_message)
    # Placeholders/links inside <code> (placeholders page / wizard paste) —
    # drop that formatting before the template is stored.
    template = strip_code_around_links(template)

    if await _offer_template_typo_fix(update, context, lang, template):
        return _wz()["TEMPLATE_TYPO_CONFIRM"]

    context.user_data["message_template"] = template
    return await _go_after_template(update, context, lang)


async def _go_after_template(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """Post-template step: warn when the template has no stream link."""
    context.user_data.pop("template_link_add", None)
    template = str(context.user_data.get("message_template") or "")
    if _end_stream_stats_available(context):
        template = _apply_end_stream_stats_to_template(context, lang, template)
        context.user_data["message_template"] = template
    if _manual_template_on(context):
        return await _go_manual_template_confirm(update, context, lang)
    if template_has_link(template):
        return await _go_wizard_draft_editor(update, context, lang)
    await _send_prompt_with_wizard_inline(
        context.bot,
        reply_chat_id(update),
        t("template_link_check", lang),
        lang,
        inline_markup=template_link_check_keyboard(lang),
        update=update,
        disable_web_page_preview=True,
    )
    _set_wizard_back(context, _wz()["TEMPLATE_LINK"])
    return _wz()["TEMPLATE_LINK"]


async def receive_template_link(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    action = (query.data or "").rsplit(":", 1)[-1]
    if action == "back":
        return await _go_template_prompt(update, context, lang)
    if action == "add":
        context.user_data["template_link_add"] = not bool(
            context.user_data.get("template_link_add")
        )
        try:
            await query.edit_message_reply_markup(
                reply_markup=template_link_check_keyboard(
                    lang,
                    add_link=bool(context.user_data.get("template_link_add")),
                )
            )
        except BadRequest:
            pass
        return _wz()["TEMPLATE_LINK"]
    if context.user_data.pop("template_link_add", False):
        template = str(context.user_data.get("message_template") or "").rstrip()
        context.user_data["message_template"] = f"{template}\n{{url}}"
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    return await _go_wizard_draft_editor(update, context, lang)


async def receive_manual_template_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """⬜️/✅ Ручной шаблон on the «Задайте формат сообщения» step."""
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    action = str(query.data or "").rsplit(":", 1)[-1]
    from stream_alert_defaults import is_edit_flow

    editing = is_edit_flow(context.user_data)
    if action == "back":
        return await _abort_manual_template_confirm(update, context, lang)
    if action == "go":
        pending = context.user_data.pop("pending_manual_edit_template", None)
        if editing and pending is not None:
            return await _save_edit_template(update, context, lang, str(pending))
        if editing:
            owner_id = query.from_user.id
            _persist_manual_template(context, owner_id, True)
            if context.user_data.get("editing_defaults"):
                from handlers.stream_defaults import reshow_defaults_after_edit

                return await reshow_defaults_after_edit(update, context, lang)
            sub_id = context.user_data.get("edit_sub_id")
            if not sub_id:
                context.user_data.clear()
                return ConversationHandler.END
            db: Database = context.application.bot_data["db"]
            sub = db.get_subscription(int(sub_id), owner_id)
            if not sub:
                await context.bot.send_message(
                    reply_chat_id(update), t("sub_not_found", lang)
                )
            else:
                sub_num = _owner_sub_number(db, owner_id, int(sub_id))
                await context.bot.send_message(
                    reply_chat_id(update),
                    t("edit_updated", lang, sub_id=sub_num),
                    reply_markup=edit_updated_keyboard(int(sub_id), lang),
                )
            context.user_data.clear()
            return ConversationHandler.END
        # «Ручной шаблон» включён: текст будет задаваться перед каждым
        # оповещением, поэтому шаг шаблона можно пропустить.
        context.user_data.setdefault("message_template", "")
        return await _go_wizard_draft_editor(update, context, lang)
    if action == "next":
        if not _manual_template_on(context):
            return _wz()["EDIT_TEMPLATE"] if editing else _wz()["TEMPLATE"]
        context.user_data.setdefault("message_template", "")
        return await _go_manual_template_confirm(update, context, lang)

    enabled = not _manual_template_on(context)
    context.user_data["manual_template"] = enabled
    _persist_manual_template(context, query.from_user.id, enabled)
    if enabled:
        return await _go_manual_template_confirm(update, context, lang)
    if editing:
        return await _reshow_edit_template_prompt(
            update, context, lang, query=query
        )
    try:
        await query.edit_message_reply_markup(
            reply_markup=_template_step_keyboard(
                context, lang, show_back=not editing, editing=editing
            )
        )
    except BadRequest:
        pass
    return _wz()["EDIT_TEMPLATE"] if editing else _wz()["TEMPLATE"]


async def receive_end_stream_stats_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """⬜️/✅ Статистика стрима under «Ручной шаблон» on stream-end templates."""
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    from stream_alert_defaults import is_edit_flow

    editing = is_edit_flow(context.user_data)
    if not _end_stream_stats_available(context):
        return _wz()["EDIT_TEMPLATE"] if editing else _wz()["TEMPLATE"]
    enabled = not _end_stream_stats_on(context)
    context.user_data["end_stream_stats"] = enabled
    current = str(context.user_data.get("message_template") or "")
    if current:
        context.user_data["message_template"] = _apply_end_stream_stats_to_template(
            context, lang, current
        )
    if editing:
        owner_id = query.from_user.id
        sub_id = context.user_data.get("edit_sub_id")
        if sub_id:
            db: Database = context.application.bot_data["db"]
            fields: dict = {"end_stream_stats": enabled}
            sub = db.get_subscription(int(sub_id), owner_id)
            if sub is not None:
                fields["message_template"] = _apply_end_stream_stats_to_template(
                    context, lang, sub.message_template or ""
                )
                context.user_data["message_template"] = fields["message_template"]
            db.update_subscription(int(sub_id), owner_id, **fields)
        return await _reshow_edit_template_prompt(
            update, context, lang, query=query
        )
    try:
        await query.edit_message_reply_markup(
            reply_markup=_template_step_keyboard(
                context, lang, show_back=True
            )
        )
    except BadRequest:
        pass
    return _wz()["TEMPLATE"]


async def _offer_template_typo_fix(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    template: str,
) -> bool:
    typos = find_placeholder_typos(template)
    if not typos:
        return False
    lines = "\n".join(
        t(
            "template_typo_item",
            lang,
            found=html.escape(found),
            suggested=html.escape(suggested),
        )
        for found, suggested in typos
    )
    context.user_data["pending_template"] = template
    await update.effective_message.reply_text(
        t("template_typo_prompt", lang, typos=lines),
        parse_mode=ParseMode.HTML,
        reply_markup=template_typo_keyboard(lang),
    )
    return True

async def receive_template_typo_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    fix = query.data.endswith(":1")
    from stream_alert_defaults import is_edit_flow

    is_edit = is_edit_flow(context.user_data)
    # A repeated tap on this keyboard already consumed pending_template; saving the
    # leftover "" wipes the template and the create aborts later at the save step.
    template = context.user_data.pop(
        "pending_template", ""
    ) or str(context.user_data.get("message_template") or "")

    if not template.strip():
        logger.warning(
            "template_typo without pending template for %s edit=%s keys=%s",
            query.from_user.id,
            is_edit,
            sorted(context.user_data.keys()),
        )
        await retire_setup_card(context.bot, query, context)
        if is_edit:
            owner_id = query.from_user.id
            context.user_data.clear()
            await context.bot.send_message(
                reply_chat_id(update),
                t("cancelled", lang),
                reply_markup=_menu(lang, owner_id),
            )
            return ConversationHandler.END
        return await _go_template_prompt(update, context, lang)

    if fix:
        template = fix_placeholder_typos(template)
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("template_typo_fixed", lang),
        )
        if is_edit:
            if _manual_template_on(context):
                context.user_data["pending_manual_edit_template"] = template
                return await _go_manual_template_confirm(update, context, lang)
            return await _save_edit_template(update, context, lang, template)
        context.user_data["message_template"] = template
        return await _go_after_template(update, context, lang)

    await retire_setup_card(context.bot, query, context)
    if is_edit:
        if _manual_template_on(context):
            context.user_data["pending_manual_edit_template"] = template
            return await _go_manual_template_confirm(update, context, lang)
        return await _save_edit_template(update, context, lang, template)

    context.user_data["message_template"] = template
    return await _go_after_template(update, context, lang)

async def receive_image_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    action = query.data.split(":", 1)[1]
    from stream_alert_defaults import is_edit_flow

    is_edit = is_edit_flow(context.user_data)

    if action == "back":
        await query.answer()
        if is_edit:
            from handlers.subscriptions import receive_edit_nav_back

            return await receive_edit_nav_back(update, context)
        return await wizard_back(update, context)

    if action == "keep":
        await query.answer()
        await retire_setup_card(context.bot, query, context)
        if is_edit:
            return await _save_edit_image(update, context, lang)
        owner_id = query.from_user.id
        context.user_data.clear()
        await context.bot.send_message(
            reply_chat_id(update),
            "✓",
            reply_markup=_menu(lang, owner_id),
        )
        return ConversationHandler.END

    if action == "delete":
        context.user_data["image_file_id"] = None
        context.user_data["image_position"] = ""
        context.user_data["edit_has_image"] = False
        await query.answer()
        await retire_setup_card(context.bot, query, context)
        if is_edit:
            return await _save_edit_image(update, context, lang)
        return await _go_after_image_step(update, context, lang)

    if action in ("next", "skip"):
        # Dynamic image checkboxes stay selected until Next; only clear when unchecked.
        if not is_dynamic_alert_image(context.user_data.get("image_file_id")):
            context.user_data["image_file_id"] = None
            context.user_data["image_position"] = ""
        await query.answer()
        await retire_setup_card(context.bot, query, context)
        if is_edit:
            return await _save_edit_image(update, context, lang)
        return await _go_after_image_step(update, context, lang)

    if action in (
        "game_cover",
        "ai_image",
        "stream_preview",
        "stream_video_preview",
        "stream_file_video_preview",
    ):
        if _is_external_wizard(context):
            allow_preview, allow_cover = _external_image_caps(context)
            allowed = set()
            if allow_preview:
                allowed.add("stream_preview")
            if allow_cover:
                allowed.update(("game_cover", "ai_image"))
            if action not in allowed:
                await query.answer()
                return _wz()["IMAGE_ASK"]
        if action in ("stream_video_preview", "stream_file_video_preview"):
            db: Database = context.application.bot_data["db"]
            entitled = await prem.has_feature(
                context.bot, db, query.from_user.id, "stream_video_preview"
            )
            if not entitled:
                await query.answer(
                    t("advanced_options_premium_only", lang), show_alert=True
                )
                return _wz()["IMAGE_ASK"]
        if action == "ai_image":
            db = context.application.bot_data["db"]
            entitled = await prem.has_feature(
                context.bot,
                db,
                query.from_user.id,
                "ai_image",
                channel=_wizard_channel(context),
            )
            if not entitled:
                await query.answer(
                    t("advanced_options_premium_only", lang), show_alert=True
                )
                return _wz()["IMAGE_ASK"]
            import bothub as bothub_mod

            if not bothub_mod.bothub_configured():
                await query.answer(t("image_ai_unavailable", lang), show_alert=True)
                return _wz()["IMAGE_ASK"]
        sentinel = {
            "game_cover": GAME_COVER_IMAGE_ID,
            "ai_image": AI_GAME_COVER_IMAGE_ID,
            "stream_preview": STREAM_PREVIEW_IMAGE_ID,
            "stream_video_preview": STREAM_VIDEO_PREVIEW_IMAGE_ID,
            "stream_file_video_preview": STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID,
        }[action]
        current = context.user_data.get("image_file_id")
        if current == sentinel:
            backup = context.user_data.get("image_backup_file_id")
            if backup and not is_dynamic_alert_image(backup):
                context.user_data["image_file_id"] = backup
                context.user_data["image_position"] = str(
                    context.user_data.get("image_backup_position") or ""
                )
                context.user_data["edit_has_image"] = True
            else:
                context.user_data["image_file_id"] = None
                context.user_data["image_position"] = ""
                context.user_data["edit_has_image"] = False
        else:
            if "image_backup_file_id" not in context.user_data:
                prev = context.user_data.get("image_file_id")
                if prev and not is_dynamic_alert_image(prev):
                    context.user_data["image_backup_file_id"] = prev
                    context.user_data["image_backup_position"] = context.user_data.get(
                        "image_position"
                    )
            context.user_data["image_file_id"] = sentinel
            context.user_data["image_position"] = "before"
            context.user_data["edit_has_image"] = True
        # Edit: persist on Apply / Skip / Delete — not on each checkbox (avoids DB lag).
        has_image = bool(is_edit and context.user_data.get("image_file_id"))
        fid = context.user_data.get("image_file_id")
        await query.answer()
        await query.edit_message_reply_markup(
            reply_markup=_image_step_keyboard(
                context, lang, has_image=has_image, fid=fid
            )
        )
        return _wz()["IMAGE_ASK"]

    # Add own image — leave dynamic checkbox; upload replaces it on success.
    await query.answer()
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t("image_send_prompt", lang),
        reply_markup=_wizard(lang, back=not is_edit),
    )
    _set_wizard_back(context, _wz()["IMAGE_UPLOAD"])
    return _wz()["IMAGE_UPLOAD"]

def _is_gif_document(document) -> bool:
    if document is None:
        return False
    mime = str(getattr(document, "mime_type", "") or "").lower()
    name = str(getattr(document, "file_name", "") or "").lower()
    return mime == "image/gif" or name.endswith(".gif")


def stored_cover_file_id_from_message(message) -> str | None:
    """Photo file_id, or prefixed animation file_id. GIF documents need re-upload."""
    photo = getattr(message, "photo", None)
    if photo:
        return photo[-1].file_id
    anim = getattr(message, "animation", None)
    file_id = getattr(anim, "file_id", None) if anim is not None else None
    if file_id:
        return custom_animation_image_id(str(file_id))
    return None


async def _animation_file_id_from_gif_document(
    bot, chat_id: int, document
) -> str | None:
    """Re-upload a GIF sent as a file so later alerts can send_animation by file_id."""
    from bot_helpers import delete_chat_message

    try:
        tg_file = await bot.get_file(document.file_id)
        data = bytes(await tg_file.download_as_bytearray())
    except Exception:
        logger.exception("custom cover GIF download failed")
        return None
    if not data:
        return None
    filename = str(getattr(document, "file_name", "") or "cover.gif")
    try:
        sent = await bot.send_animation(
            chat_id,
            animation=InputFile(BytesIO(data), filename=filename),
            disable_notification=True,
        )
    except Exception:
        logger.exception("custom cover GIF re-upload failed")
        return None
    anim = getattr(sent, "animation", None)
    file_id = getattr(anim, "file_id", None) if anim is not None else None
    try:
        await delete_chat_message(
            bot, chat_id, sent.message_id, kind="bot_own"
        )
    except Exception:
        logger.warning("custom cover GIF preview delete failed", exc_info=True)
    return str(file_id) if file_id else None


async def receive_image_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    message = update.effective_message
    stored = stored_cover_file_id_from_message(message)
    if not stored:
        document = getattr(message, "document", None)
        if _is_gif_document(document):
            raw = await _animation_file_id_from_gif_document(
                context.bot, message.chat_id, document
            )
            if raw:
                stored = custom_animation_image_id(raw)
    if not stored:
        await message.reply_text(t("image_need_photo", lang))
        return _wz()["IMAGE_UPLOAD"]
    context.user_data["image_file_id"] = stored
    await message.reply_text(
        _image_position_prompt(context, lang),
        reply_markup=_image_position_markup(context, lang),
    )
    _set_wizard_back(context, _wz()["IMAGE_POSITION"])
    return _wz()["IMAGE_POSITION"]


def _template_caption_length(context: ContextTypes.DEFAULT_TYPE) -> int:
    from twitch import telegram_caption_length, template_uses_html

    template = str(context.user_data.get("message_template") or "")
    return telegram_caption_length(
        template, html_mode=template_uses_html(template)
    )


def _image_position_allows_before(context: ContextTypes.DEFAULT_TYPE) -> bool:
    from twitch import TELEGRAM_CAPTION_LIMIT

    return _template_caption_length(context) <= TELEGRAM_CAPTION_LIMIT


def _image_position_prompt(context: ContextTypes.DEFAULT_TYPE, lang: str) -> str:
    prompt = t("image_position_prompt", lang)
    if _image_position_allows_before(context):
        return prompt
    return (
        prompt
        + "\n\n"
        + t(
            "image_position_caption_too_long",
            lang,
            length=_template_caption_length(context),
        )
    )


def _image_position_markup(context: ContextTypes.DEFAULT_TYPE, lang: str):
    return image_position_keyboard(
        lang, allow_before=_image_position_allows_before(context)
    )


async def receive_image_position(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    position = query.data.split(":", 1)[1]
    if position not in ("before", "after"):
        return _wz()["IMAGE_POSITION"]
    if position == "before" and not _image_position_allows_before(context):
        await query.edit_message_text(
            _image_position_prompt(context, lang),
            reply_markup=_image_position_markup(context, lang),
        )
        return _wz()["IMAGE_POSITION"]
    context.user_data["image_position"] = position
    await retire_setup_card(context.bot, query, context)
    from stream_alert_defaults import is_edit_flow

    if is_edit_flow(context.user_data):
        return await _save_edit_image(update, context, lang)
    return await _go_after_image_step(update, context, lang)

async def receive_strip_name_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":cancel"):
        return await cancel(update, context)
    if query.data.endswith(":back"):
        return await wizard_back(update, context)
    lang = _user_lang(context, query.from_user.id)
    enabled = not bool(context.user_data.get("strip_name_mentions"))
    context.user_data["strip_name_mentions"] = enabled
    from stream_alert_defaults import is_edit_flow, update_defaults_draft

    editing = is_edit_flow(context.user_data)
    if editing and context.user_data.get("editing_defaults"):
        update_defaults_draft(context.user_data, strip_name_mentions=enabled)
    elif editing:
        db: Database = context.application.bot_data["db"]
        owner_id = query.from_user.id
        sub_id = int(context.user_data["edit_sub_id"])
        db.update_subscription(sub_id, owner_id, strip_name_mentions=enabled)
    try:
        await query.edit_message_reply_markup(
            reply_markup=_template_step_keyboard(
                context,
                lang,
                show_back=True,
                editing=editing,
                strip_enabled=enabled,
            )
        )
    except BadRequest:
        pass
    return _wz()["EDIT_TEMPLATE"] if editing else _wz()["TEMPLATE"]

async def _go_after_link_preview_step(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After preview choice (or skip): upcoming → reminder minutes; else → delay."""
    context.user_data.setdefault("delay_minutes", 0)
    context.user_data.setdefault("suppress_repeat_minutes", 0)
    if context.user_data.get("alert_type") == "upcoming":
        context.user_data["notify_on_live"] = False
        context.user_data["notify_on_end"] = False
        return await _go_schedule_reminder_minutes(update, context, lang)
    return await _go_delay_prompt(update, context, lang)

async def _go_after_ignore_keywords(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    if context.user_data.get("advanced_options_done"):
        # Preview was chosen on Extras; re-force off if image won later.
        if (
            context.user_data.get("image_file_id")
            or context.user_data.get("adv_want_image")
        ):
            context.user_data["disable_link_preview"] = True
            context.user_data["adv_want_preview"] = False
        return await _go_after_link_preview_step(update, context, lang)
    if context.user_data.get("image_file_id"):
        context.user_data["disable_link_preview"] = True
        return await _go_after_link_preview_step(update, context, lang)
    template = str(context.user_data.get("message_template") or "")
    if not template_has_link(template):
        # No URL in template → nothing to preview; skip the ask.
        context.user_data["disable_link_preview"] = True
        return await _go_after_link_preview_step(update, context, lang)
    return await _go_link_preview_prompt(update, context, lang)

async def receive_ignore_keywords(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if text in all_wizard_nav_buttons():
        if text in all_btn_texts("wizard_cancel"):
            return await cancel(update, context)
        return await wizard_back(update, context)
    if is_menu_button(text):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["IGNORE_KEYWORDS"]

    context.user_data["ignore_keywords"] = normalize_ignore_keywords(text)
    return await _go_after_ignore_keywords(update, context, lang)

async def receive_ignore_keywords_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    return await wizard_back(update, context)

async def receive_ignore_keywords_skip(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    context.user_data["ignore_keywords"] = ""
    await retire_setup_card(context.bot, query, context)
    return await _go_after_ignore_keywords(update, context, lang)

async def receive_ignore_keywords_global_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    new_val = not bool(context.user_data.get("use_global_ignore"))
    context.user_data["use_global_ignore"] = new_val
    editing = bool(
        context.user_data.get("wizard_edit") and context.user_data.get("edit_sub_id")
    )
    if editing:
        # Edit toggle is apply-and-finish for both directions; create wizard
        # keeps the flag in user_data until the final save.
        db: Database = context.application.bot_data["db"]
        owner_id = query.from_user.id
        sub_id = int(context.user_data["edit_sub_id"])
        sub_num = _owner_sub_number(db, owner_id, sub_id)
        await retire_setup_card(context.bot, query, context)
        if not db.update_subscription(sub_id, owner_id, use_global_ignore=new_val):
            await context.bot.send_message(
                reply_chat_id(update), t("sub_not_found", lang)
            )
        else:
            await context.bot.send_message(
                reply_chat_id(update),
                t("edit_updated", lang, sub_id=sub_num),
                reply_markup=edit_updated_keyboard(sub_id, lang),
            )
        context.user_data.clear()
        return ConversationHandler.END

    if not new_val:
        as_cancel = bool(context.user_data.get("ignore_keywords_as_cancel"))
        from handlers.settings import _igdb_kb_flags

        db: Database = context.application.bot_data["db"]
        show_igdb, has_igdb = _igdb_kb_flags(db, query.from_user.id)
        await query.edit_message_reply_markup(
            reply_markup=ignore_keywords_keyboard(
                lang,
                as_cancel=as_cancel,
                use_global=False,
                show_back=not as_cancel,
                show_cancel=not as_cancel,
                show_igdb=show_igdb,
                has_igdb=has_igdb,
            )
        )
        return _wz()["IGNORE_KEYWORDS"]

    await retire_setup_card(context.bot, query, context)
    context.user_data.setdefault("ignore_keywords", "")
    return await _go_after_ignore_keywords(update, context, lang)

async def receive_link_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    context.user_data["disable_link_preview"] = query.data.endswith(":1")
    await retire_setup_card(context.bot, query, context)
    return await _go_after_link_preview_step(update, context, lang)

async def receive_delay_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    if query.data.endswith(":1"):
        context.user_data["after_delay_state"] = _wz()["DELAY_MINUTES"]
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("delay_minutes_prompt", lang),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["DELAY_MINUTES"])
        return _wz()["DELAY_MINUTES"]
    context.user_data["delay_minutes"] = 0
    context.user_data["after_delay_state"] = _wz()["DELAY_SEND"]
    return await _continue_after_delay(update, context, lang)

async def receive_delay_minutes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["DELAY_MINUTES"]
    if not raw.isdigit() or int(raw) < 1:
        await update.effective_message.reply_text(t("minutes_positive_invalid", lang))
        return _wz()["DELAY_MINUTES"]
    context.user_data["delay_minutes"] = int(raw)
    context.user_data["after_delay_state"] = _wz()["DELAY_MINUTES"]
    return await _continue_after_delay(update, context, lang)

async def receive_repeat_allow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    if query.data.endswith(":1"):
        context.user_data["suppress_repeat_minutes"] = 0
        return await _go_after_repeat(update, context, lang)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t("repeat_mute_prompt", lang),
        reply_markup=_wizard(lang),
    )
    _set_wizard_back(context, _wz()["REPEAT_MUTE_MINUTES"])
    return _wz()["REPEAT_MUTE_MINUTES"]

async def receive_repeat_mute_minutes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["REPEAT_MUTE_MINUTES"]
    if not raw.isdigit() or int(raw) < 1:
        await update.effective_message.reply_text(t("minutes_positive_invalid", lang))
        return _wz()["REPEAT_MUTE_MINUTES"]
    context.user_data["suppress_repeat_minutes"] = int(raw)
    return await _go_after_repeat(update, context, lang)

async def receive_schedule_reminder_ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    if query.data.endswith(":0"):
        context.user_data["schedule_reminder_minutes"] = 0
        context.user_data["schedule_reminder_configured"] = False
        context.user_data.pop("notify_on_live", None)
        return await _go_before_dest_step(update, context, lang)
    context.user_data["notify_on_live"] = False
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t("schedule_reminder_minutes_prompt", lang),
        reply_markup=_wizard(lang),
    )
    _set_wizard_back(context, _wz()["SCHEDULE_REMINDER_MINUTES"])
    return _wz()["SCHEDULE_REMINDER_MINUTES"]

async def receive_schedule_reminder_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["SCHEDULE_REMINDER_MINUTES"]
    if not raw.isdigit() or int(raw) < 1:
        await update.effective_message.reply_text(
            t("minutes_positive_invalid", lang)
        )
        return _wz()["SCHEDULE_REMINDER_MINUTES"]
    context.user_data["schedule_reminder_minutes"] = int(raw)
    context.user_data["schedule_reminder_configured"] = True
    return await _go_after_schedule_minutes(update, context, lang)


async def _go_after_schedule_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    if context.user_data.get("alert_type") == "upcoming" and (
        context.user_data.get("adv_want_schedule_cancel")
        or context.user_data.get("notify_on_schedule_cancel")
    ):
        if not (context.user_data.get("schedule_cancel_template") or "").strip():
            return await _go_schedule_cancel_template_prompt(update, context, lang)
        context.user_data["notify_on_schedule_cancel"] = True
    else:
        context.user_data["notify_on_schedule_cancel"] = False
        context.user_data["schedule_cancel_template"] = ""
    return await _go_before_dest_step(update, context, lang)


async def _go_schedule_cancel_template_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    text = t(
        "schedule_cancel_template_prompt",
        lang,
        placeholders_link=placeholders_link_html(lang),
    )
    chat_id = reply_chat_id(update)
    markup = _wizard(lang)
    if update.callback_query:
        await context.bot.send_message(
            chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
    else:
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
    _set_wizard_back(context, _wz()["SCHEDULE_CANCEL_TEMPLATE"])
    return _wz()["SCHEDULE_CANCEL_TEMPLATE"]


async def receive_schedule_cancel_template(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["SCHEDULE_CANCEL_TEMPLATE"]
    if not raw:
        await update.effective_message.reply_text(
            t(
                "schedule_cancel_template_prompt",
                lang,
                placeholders_link=placeholders_link_html(lang),
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_wizard(lang),
        )
        return _wz()["SCHEDULE_CANCEL_TEMPLATE"]
    context.user_data["schedule_cancel_template"] = message_text_for_template(
        update.effective_message
    )
    context.user_data["notify_on_schedule_cancel"] = True
    context.user_data["adv_want_schedule_cancel"] = True
    return await _go_before_dest_step(update, context, lang)


_LIVE_ADDON_CLEAR_KEYS = (
    "message_template",
    "pending_template",
    "pending_template_preview_disabled",
    "image_file_id",
    "image_position",
    "ignore_keywords",
    "use_global_ignore",
    "disable_link_preview",
    "disable_notification",
    "strip_name_mentions",
    "attach_chat_button",
    "attach_live_remind_button",
    "top_donations",
    "top_donations_template",
    "notify_on_collab",
    "collab_message_template",
    "collab_edit_previous",
    "adv_want_collab",
    "delay_minutes",
    "suppress_repeat_minutes",
    "dest_type",
    "delete_previous",
    "pin_message",
    "notify_delete_fail",
    "delete_previous_after_minutes",
    "pin_unpin_after_minutes",
    "pending_chat_id",
    "pending_thread_id",
    "channel_input_was_url",
)

async def receive_schedule_live_add(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    owner_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    sub_id = context.user_data.get("pending_live_sub_id")
    sub = db.get_subscription(sub_id, owner_id) if sub_id else None
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END

    if query.data.endswith(":0"):
        await retire_setup_card(context.bot, query, context)
        user_sub_num = _owner_sub_number(db, owner_id, sub.id)
        thread_note = (
            t("thread_note", lang, thread_id=sub.thread_id) if sub.thread_id else ""
        )
        remind = int(sub.schedule_reminder_minutes or 0)
        text = t(
            "setup_schedule_only_done",
            lang,
            sub_id=user_sub_num,
            platform=_platform_label(getattr(sub, "stream_platform", None), lang),
            twitch_username=sub.twitch_username,
            schedule_reminder_note=t(
                "schedule_reminder_yes_note", lang, minutes=remind
            ),
            dest=dest_label(sub.dest_type, lang),
            thread_note=thread_note,
        )
        await context.bot.send_message(reply_chat_id(update), text, reply_markup=_menu(lang, owner_id))
        context.user_data.clear()
        return ConversationHandler.END

    await retire_setup_card(context.bot, query, context)
    context.user_data["edit_sub_id"] = sub.id
    context.user_data["live_addon_pass"] = True
    context.user_data["skip_schedule_check"] = True
    context.user_data["notify_on_live"] = True
    context.user_data["twitch_username"] = sub.twitch_username
    context.user_data["twitch_user_id"] = sub.twitch_user_id
    context.user_data["schedule_reminder_minutes"] = sub.schedule_reminder_minutes
    context.user_data["schedule_reminder_configured"] = sub.schedule_reminder_configured
    context.user_data.pop("pending_live_sub_id", None)
    for key in _LIVE_ADDON_CLEAR_KEYS:
        context.user_data.pop(key, None)
    return await _go_template_prompt(update, context, lang)

def _dest_phase_is_early(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return context.user_data.get("dest_phase") == "early"


# PostHog: why channel/group dest bind never finished (abandon-only).
_DEST_BIND_BLOCK_REASON = "dest_bind_block_reason"
_DEST_BIND_BLOCK_CHAT_ID = "dest_bind_block_chat_id"
_DEST_SELECTION_ABANDON_SENT = "dest_selection_abandon_sent"
_DEST_BIND_TTL_SECONDS = 30 * 60
_DEST_ABANDON_REASONS = frozenset(
    {"bot_not_added", "no_publish_rights", "user_cancelled", "user_left"}
)


def _dest_bind_ttl_job_name(user_id: int) -> str:
    return f"dest_bind_ttl_{int(user_id)}"


def _dest_bind_in_progress(data: dict) -> bool:
    if data.get("pending_dest_add") or data.get("pending_dest_wait"):
        return True
    return bool(data.get(_DEST_BIND_BLOCK_REASON))


def _note_dest_bind_block(
    context: ContextTypes.DEFAULT_TYPE, reason: str, chat_id: int = 0
) -> None:
    if reason not in _DEST_ABANDON_REASONS:
        return
    context.user_data[_DEST_BIND_BLOCK_REASON] = reason
    context.user_data[_DEST_BIND_BLOCK_CHAT_ID] = int(chat_id or 0)


def _dest_bind_job_queue(context: ContextTypes.DEFAULT_TYPE):
    app = getattr(context, "application", None)
    if app is not None:
        jq = getattr(app, "job_queue", None)
        if jq is not None:
            return jq
    return getattr(context, "job_queue", None)


def _unschedule_dest_bind_ttl(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> None:
    jq = _dest_bind_job_queue(context)
    if jq is None or not hasattr(jq, "get_jobs_by_name"):
        return
    name = _dest_bind_ttl_job_name(user_id)
    try:
        jobs = jq.get_jobs_by_name(name)
    except Exception:
        logger.exception("dest_bind_ttl unschedule failed user_id=%s", user_id)
        return
    if not jobs:
        return
    try:
        for job in jobs:
            job.schedule_removal()
    except TypeError:
        # MagicMock / non-iterable in tests without a real job queue.
        return
    except Exception:
        logger.exception("dest_bind_ttl unschedule failed user_id=%s", user_id)


def _clear_dest_bind_tracking(
    context: ContextTypes.DEFAULT_TYPE, *, user_id: int | None = None
) -> None:
    ud = context.user_data if isinstance(context.user_data, dict) else {}
    uid = int(user_id or 0)
    if not uid:
        pending = ud.get("pending_dest_wait") or ud.get("pending_dest_add") or {}
        uid = int(pending.get("user_id") or 0)
    if uid:
        _unschedule_dest_bind_ttl(context, uid)
    for key in (
        _DEST_BIND_BLOCK_REASON,
        _DEST_BIND_BLOCK_CHAT_ID,
        _DEST_SELECTION_ABANDON_SENT,
    ):
        ud.pop(key, None)


def _capture_dest_selection_abandoned(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    reason: str,
    *,
    data: dict | None = None,
) -> None:
    """Emit dest_chat_selection_abandoned once per bind session (abandon-only)."""
    ud = data if data is not None else (
        context.user_data if isinstance(context.user_data, dict) else {}
    )
    if not isinstance(ud, dict):
        return
    if ud.get(_DEST_SELECTION_ABANDON_SENT):
        return
    if not _dest_bind_in_progress(ud):
        return
    if reason not in _DEST_ABANDON_REASONS:
        reason = "user_left"
    chat_id = int(
        ud.get(_DEST_BIND_BLOCK_CHAT_ID)
        or (ud.get("pending_dest_wait") or {}).get("chat_id")
        or 0
    )
    analytics.capture(
        int(user_id),
        "dest_chat_selection_abandoned",
        {
            "subscription_id": int(ud.get("edit_sub_id") or 0),
            "chat_id": chat_id,
            "reason": reason,
            "dest_type": str(ud.get("dest_type") or ""),
        },
    )
    ud[_DEST_SELECTION_ABANDON_SENT] = True
    _unschedule_dest_bind_ttl(context, int(user_id))


def capture_dest_selection_on_cancel(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> None:
    """Cancel mid channel/group bind → reason=user_cancelled (wins over last note)."""
    _capture_dest_selection_abandoned(context, user_id, "user_cancelled")
    _clear_dest_bind_tracking(context, user_id=user_id)


def capture_dest_selection_on_leave(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> None:
    """Back / menu / TTL: last block note, else user_left."""
    ud = context.user_data if isinstance(context.user_data, dict) else {}
    reason = str(ud.get(_DEST_BIND_BLOCK_REASON) or "user_left")
    _capture_dest_selection_abandoned(context, user_id, reason)
    _clear_dest_bind_tracking(context, user_id=user_id)


async def _dest_bind_ttl_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """30 min after start of bind: still pending → abandoned."""
    job = getattr(context, "job", None)
    payload = getattr(job, "data", None) or {}
    user_id = int(payload.get("user_id") or 0)
    if not user_id:
        return
    try:
        ud = context.application.user_data[user_id]
    except Exception:
        return
    if not isinstance(ud, dict):
        return
    if int(ud.get("pending_chat_id") or 0) and not ud.get("pending_dest_wait"):
        # Bound destination already chosen — do not treat as abandon.
        if not ud.get("pending_dest_add"):
            _clear_dest_bind_tracking(
                SimpleNamespace(
                    application=context.application,
                    user_data=ud,
                    job_queue=getattr(context.application, "job_queue", None),
                ),
                user_id=user_id,
            )
            return
    if not _dest_bind_in_progress(ud):
        return
    thin = SimpleNamespace(
        application=context.application,
        user_data=ud,
        job_queue=getattr(context.application, "job_queue", None),
    )
    reason = str(ud.get(_DEST_BIND_BLOCK_REASON) or "user_left")
    _capture_dest_selection_abandoned(thin, user_id, reason, data=ud)
    ud.pop("pending_dest_add", None)
    ud.pop("pending_dest_wait", None)
    _clear_dest_bind_tracking(thin, user_id=user_id)


def _schedule_dest_bind_ttl(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> None:
    jq = _dest_bind_job_queue(context)
    if jq is None or not hasattr(jq, "run_once"):
        return
    uid = int(user_id)
    name = _dest_bind_ttl_job_name(uid)
    _unschedule_dest_bind_ttl(context, uid)
    try:
        jq.run_once(
            _dest_bind_ttl_job,
            when=_DEST_BIND_TTL_SECONDS,
            data={"user_id": uid},
            name=name,
            job_kwargs={
                "id": name,
                "replace_existing": True,
                "misfire_grace_time": max(120, _DEST_BIND_TTL_SECONDS + 60),
                "coalesce": True,
            },
        )
    except Exception:
        logger.exception("dest_bind_ttl schedule failed user_id=%s", uid)


async def _continue_after_dest_bound(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After a destination is bound: early → Twitch channel; final → delete-old/finish."""
    _clear_dest_bind_tracking(
        context, user_id=int(getattr(update.effective_user, "id", 0) or 0)
    )
    context.user_data.pop("pending_dest_wait", None)
    context.user_data.pop("pending_dest_add", None)
    if _dest_phase_is_early(context):
        context.user_data["dest_early_set"] = True
        return await _go_channel_prompt(update, context, lang)
    return await _prompt_delete_old(update, context, lang)


async def _prompt_request_chat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    for_channel: bool,
) -> int:
    """Channel/group bind — inline startgroup/startchannel URL (Android-safe).

    ReplyKeyboard Request Chat often fails to show on Android over sticky main
    menu. Deep-link URL buttons open Telegram's native add-bot picker instead;
    my_chat_member + pending_dest_add finishes the bind.
    """
    from config import TELEGRAM_BOT_USERNAME

    context.user_data["dest_type"] = "channel" if for_channel else "group"
    context.user_data["discord_webhook"] = ""
    context.user_data["webhook_url"] = ""
    context.user_data["webhook_secret"] = ""
    context.user_data["request_chat_for_channel"] = for_channel
    user_id = update.effective_user.id
    context.user_data["pending_dest_add"] = {
        "user_id": user_id,
        "for_channel": for_channel,
    }
    context.user_data.pop(_DEST_SELECTION_ABANDON_SENT, None)
    _schedule_dest_bind_ttl(context, user_id)
    prompt_key = (
        "dest_request_channel_prompt" if for_channel else "dest_request_group_prompt"
    )
    # Final dest step gets Back → dest type; early keeps Cancel only.
    back = not _dest_phase_is_early(context)
    markup = dest_bind_keyboard(
        lang,
        for_channel=for_channel,
        bot_username=TELEGRAM_BOT_USERNAME,
        back=back,
    )
    query = update.callback_query
    if query:
        try:
            await query.edit_message_text(t(prompt_key, lang), reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update),
                t(prompt_key, lang),
                reply_markup=markup,
            )
    else:
        await context.bot.send_message(
            reply_chat_id(update),
            t(prompt_key, lang),
            reply_markup=markup,
        )
    _set_wizard_back(context, _wz()["DEST_CHAT"])
    return _wz()["DEST_CHAT"]


def _dest_bind_inline_markup(
    context: ContextTypes.DEFAULT_TYPE, lang: str, *, for_channel: bool
):
    """Both bind actions stay inline — ReplyKeyboard Request Chat fails on Android."""
    from config import TELEGRAM_BOT_USERNAME

    back = not _dest_phase_is_early(context)
    return dest_bind_keyboard(
        lang,
        for_channel=for_channel,
        bot_username=TELEGRAM_BOT_USERNAME,
        back=back,
    )


async def open_dest_request_chat(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Inline «Choose … (bot already there)» → ask for @ / link / ID / forward."""
    query = update.callback_query
    if query:
        await query.answer()
    lang = _user_lang(context, update.effective_user.id)
    for_channel = bool(context.user_data.get("request_chat_for_channel"))
    user_id = update.effective_user.id
    context.user_data["pending_dest_add"] = {
        "user_id": user_id,
        "for_channel": for_channel,
    }
    context.user_data.pop(_DEST_SELECTION_ABANDON_SENT, None)
    _schedule_dest_bind_ttl(context, user_id)
    text = t("dest_request_pick_hint", lang)
    markup = _dest_bind_inline_markup(context, lang, for_channel=for_channel)
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update), text, reply_markup=markup
            )
    else:
        await context.bot.send_message(
            reply_chat_id(update), text, reply_markup=markup
        )
    _set_wizard_back(context, _wz()["DEST_CHAT"])
    return _wz()["DEST_CHAT"]


async def resume_dest_bind_after_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int | None:
    """Private ``/start bind`` after startgroup when bot already in chat — keep wizard."""
    pending = context.user_data.get("pending_dest_add")
    dest_type = str(context.user_data.get("dest_type") or "").lower()
    if not pending and dest_type not in ("channel", "group"):
        return None
    lang = _user_lang(context, update.effective_user.id)
    for_channel = bool(
        (pending or {}).get("for_channel")
        if pending is not None
        else context.user_data.get("request_chat_for_channel")
        or dest_type == "channel"
    )
    user_id = update.effective_user.id
    context.user_data["dest_type"] = "channel" if for_channel else "group"
    context.user_data["request_chat_for_channel"] = for_channel
    context.user_data["pending_dest_add"] = {
        "user_id": user_id,
        "for_channel": for_channel,
    }
    context.user_data.pop(_DEST_SELECTION_ABANDON_SENT, None)
    _schedule_dest_bind_ttl(context, user_id)
    await update.effective_message.reply_text(
        t("dest_request_pick_hint", lang),
        reply_markup=_dest_bind_inline_markup(
            context, lang, for_channel=for_channel
        ),
    )
    _set_wizard_back(context, _wz()["DEST_CHAT"])
    return _wz()["DEST_CHAT"]


async def receive_dest_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    dest_type = query.data.split(":", 1)[1]
    early = _dest_phase_is_early(context)

    if dest_type == "skip":
        if not early:
            # Stale Skip from an old early-step message: re-render the final picker.
            await _prompt_dest_step(update, context, lang, edit=True)
            return _wz()["DEST_TYPE"]
        # early_only: Skip is not offered; ignore stale callbacks.
        if await _wizard_skip_final_dest(context, query.from_user.id):
            return _wz()["DEST_TYPE"]
        context.user_data.pop("dest_type", None)
        context.user_data.pop("pending_chat_id", None)
        context.user_data.pop("pending_thread_id", None)
        context.user_data.pop("discord_webhook", None)
        context.user_data.pop("webhook_url", None)
        context.user_data.pop("webhook_secret", None)
        context.user_data.pop("dest_early_set", None)
        context.user_data.pop("pending_dest_add", None)
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return await _go_channel_prompt(update, context, lang)

    if dest_type in ("silent", "silent_back"):
        # Legacy callbacks from the removed dest-screen checkbox.
        await _prompt_dest_step(update, context, lang, edit=True)
        return _wz()["DEST_TYPE"]

    if dest_type == "silent_continue":
        dest_type = "continue"

    if dest_type == "continue":
        if early or not _wizard_dest_ready(context.user_data):
            return _wz()["DEST_TYPE"]
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        chat_id = int(
            context.user_data.get("pending_chat_id")
            or context.user_data.get("dest_chat_id")
            or query.from_user.id
        )
        context.user_data["pending_chat_id"] = chat_id
        if context.user_data.get("dest_type") == "dm":
            return await _continue_after_dm_dest(
                update, context, lang, edit_query=query
            )
        return await _prompt_delete_old(update, context, lang)

    context.user_data["dest_type"] = dest_type

    if not early:
        notice = _dest_unsupported_notice(
            context.user_data, dest_type, lang
        ).strip()
        if notice:
            await context.bot.send_message(reply_chat_id(update), notice)

    if dest_type == "dm":
        has_payload = bool(
            context.user_data.get("edit_sub_id")
            or (
                context.user_data.get("twitch_username")
                and context.user_data.get("twitch_user_id")
                and _wizard_has_template(context.user_data)
            )
        )
        if not early and not has_payload:
            missing = [
                key
                for key in ("twitch_username", "twitch_user_id", "message_template")
                if not context.user_data.get(key)
            ]
            logger.warning(
                "dest:dm without create payload for %s missing=%s keys=%s",
                query.from_user.id,
                missing,
                sorted(context.user_data.keys()),
            )
            try:
                await retire_setup_card(context.bot, query, context)
            except BadRequest:
                pass
            await _notify_wizard_session_lost(
                update, context, lang, query.from_user.id
            )
            context.user_data.clear()
            return ConversationHandler.END
        context.user_data["pending_chat_id"] = query.from_user.id
        context.user_data["pending_thread_id"] = None
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["pin_message"] = False
        context.user_data["discord_webhook"] = ""
        context.user_data["webhook_url"] = ""
        context.user_data["webhook_secret"] = ""
        if early:
            try:
                await retire_setup_card(context.bot, query, context)
            except BadRequest:
                pass
            return await _continue_after_dest_bound(update, context, lang)
        return await _continue_after_dm_dest(
            update, context, lang, edit_query=query
        )

    if dest_type == "discord":
        context.user_data["pin_message"] = False
        context.user_data["adv_want_pin"] = False
        context.user_data["webhook_url"] = ""
        context.user_data["webhook_secret"] = ""
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("discord_setup", lang),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["DEST_CHAT"])
        return _wz()["DEST_CHAT"]

    if dest_type == "max":
        from config import MAX_BOT_USERNAME

        context.user_data["pin_message"] = False
        context.user_data["adv_want_pin"] = False
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["discord_webhook"] = ""
        context.user_data["webhook_url"] = ""
        context.user_data["webhook_secret"] = ""
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("max_setup", lang, bot=MAX_BOT_USERNAME),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["DEST_CHAT"])
        return _wz()["DEST_CHAT"]

    if dest_type == "vk":
        alert_type = str(context.user_data.get("alert_type") or "")
        if lang == "uk" or alert_type not in ("", "live"):
            # VK wall autoposting: hidden for the Ukrainian locale and non-live alerts.
            return await _go_dest_prompt(update, context, lang)
        context.user_data["pin_message"] = False
        context.user_data["adv_want_pin"] = False
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["discord_webhook"] = ""
        context.user_data["webhook_url"] = ""
        context.user_data["webhook_secret"] = ""
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("vk_setup", lang),
            reply_markup=_wizard(lang),
        )
        _set_wizard_back(context, _wz()["DEST_CHAT"])
        return _wz()["DEST_CHAT"]

    if dest_type == "webhook":
        context.user_data["pin_message"] = False
        context.user_data["adv_want_pin"] = False
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["discord_webhook"] = ""
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            webhook_setup_html(lang),
            reply_markup=_wizard(lang),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        _set_wizard_back(context, _wz()["DEST_CHAT"])
        return _wz()["DEST_CHAT"]

    if dest_type in ("channel", "group", "chat"):
        for_channel = dest_type != "group"
        if dest_type == "chat":
            # Legacy callback: treat as channel bind entry.
            for_channel = True
        return await _prompt_request_chat(
            update, context, lang, for_channel=for_channel
        )

    return _wz()["DEST_TYPE"]


def _streamer_topic_init_flags(context: ContextTypes.DEFAULT_TYPE, db: Database, user_id: int) -> None:
    """Seed from Extras checkbox / existing topic; keep icon from DB when set."""
    twitch_uid = str(context.user_data.get("twitch_user_id") or "").strip()
    row = db.get_streamer_topic(user_id, twitch_uid) if twitch_uid else None
    if "streamer_topic_enabled" not in context.user_data:
        if context.user_data.get("adv_want_streamer_topic"):
            context.user_data["streamer_topic_enabled"] = True
        elif row is not None:
            context.user_data["streamer_topic_enabled"] = bool(row.get("enabled"))
        else:
            context.user_data["streamer_topic_enabled"] = False
    if "streamer_topic_icon" not in context.user_data:
        context.user_data["streamer_topic_icon"] = (
            str(row.get("icon_emoji") or "") if row else ""
        )


async def _continue_after_dm_dest(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    edit_query=None,
) -> int:
    """After dest=DM: streamer-topic step only if Extras «Создать топик» is on."""
    if context.user_data.get("adv_want_streamer_topic"):
        return await _go_streamer_topic_prompt(
            update, context, lang, edit_query=edit_query
        )
    context.user_data["streamer_topic_enabled"] = False
    if edit_query is not None:
        try:
            await retire_setup_card(context.bot, edit_query, context)
        except BadRequest:
            pass
    user_id = update.effective_user.id
    chat_id = context.user_data.get("pending_chat_id", user_id)
    thread_id = context.user_data.get("pending_thread_id")
    return await _finish_subscription(
        update, context, user_id, chat_id, thread_id
    )


async def _go_streamer_topic_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    edit_query=None,
) -> int:
    from dm_topics import STREAMER_TOPIC_LIMIT, streamer_topic_slots_used

    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    _streamer_topic_init_flags(context, db, user_id)
    used = streamer_topic_slots_used(db, user_id)
    text = t(
        "dest_streamer_topic_prompt",
        lang,
        used=used,
        limit=STREAMER_TOPIC_LIMIT,
    )
    markup = dest_streamer_topic_keyboard(
        lang,
        enabled=bool(context.user_data.get("streamer_topic_enabled")),
        icon_emoji=str(context.user_data.get("streamer_topic_icon") or ""),
    )
    chat_id = reply_chat_id(update)
    if edit_query is not None:
        try:
            await edit_query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(chat_id, text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    _set_wizard_back(context, _wz()["DEST_STREAMER_TOPIC"])
    return _wz()["DEST_STREAMER_TOPIC"]


async def _streamer_topic_premium_upsell(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, lang: str
) -> int:
    """Same pattern as advanced_options Premium checkboxes."""
    from premium_handlers import send_premium_screen

    query = update.callback_query
    user_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    await query.answer(t("advanced_options_premium_only", lang), show_alert=True)
    await send_premium_screen(
        context.bot,
        user_id,
        lang,
        db,
        update=update,
        context=context,
        source="dest_streamer_topic",
        feature="advanced_mode",
    )
    return _wz()["DEST_STREAMER_TOPIC"]


async def receive_dest_streamer_topic(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    user_id = query.from_user.id
    action = (query.data or "").split(":", 1)[-1]
    _streamer_topic_init_flags(context, db, user_id)

    if action == "toggle":
        turning_on = not bool(context.user_data.get("streamer_topic_enabled"))
        if turning_on and not await prem.has_feature(
            context.bot,
            db,
            user_id,
            "advanced_mode",
            channel=_wizard_channel(context),
        ):
            return await _streamer_topic_premium_upsell(
                update, context, lang=lang
            )
        await query.answer()
        context.user_data["streamer_topic_enabled"] = turning_on
        return await _go_streamer_topic_prompt(
            update, context, lang, edit_query=query
        )

    if action == "icon":
        await query.answer()
        await query.edit_message_text(
            t("dest_streamer_topic_icon_ask", lang),
            reply_markup=dest_streamer_topic_icon_keyboard(lang),
        )
        _set_wizard_back(context, _wz()["DEST_STREAMER_TOPIC_ICON"])
        return _wz()["DEST_STREAMER_TOPIC_ICON"]

    if action == "icon_skip":
        await query.answer()
        return await _go_streamer_topic_prompt(
            update, context, lang, edit_query=query
        )

    if action == "back":
        await query.answer()
        for key in (
            "streamer_topic_enabled",
            "streamer_topic_icon",
            "dest_type",
            "pending_chat_id",
            "pending_thread_id",
            "delete_previous",
            "notify_delete_fail",
            "pin_message",
            "delete_previous_after_minutes",
            "pin_unpin_after_minutes",
            "discord_webhook",
            "webhook_url",
            "webhook_secret",
        ):
            context.user_data.pop(key, None)
        if context.user_data.pop("wizard_draft_screen", None):
            draft_id = int(context.user_data.get("edit_sub_id") or 0)
            return await _reshow_wizard_draft_root(
                update, context, sub_id=draft_id, lang=lang, edit_query=query
            )
        return await _go_dest_prompt(update, context, lang)

    if action in ("delete_yes", "delete_no"):
        from dm_topics import disable_streamer_topic

        await query.answer()
        twitch_uid = str(context.user_data.get("twitch_user_id") or "").strip()
        await disable_streamer_topic(
            context.bot,
            db,
            user_id,
            twitch_uid,
            delete_topic=(action == "delete_yes"),
        )
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return await _finish_subscription(
            update, context, user_id, user_id, None
        )

    if action != "done":
        await query.answer()
        return _wz()["DEST_STREAMER_TOPIC"]

    want = bool(context.user_data.get("streamer_topic_enabled"))
    twitch_uid = str(context.user_data.get("twitch_user_id") or "").strip()
    login = str(context.user_data.get("twitch_username") or "").strip()
    icon = str(context.user_data.get("streamer_topic_icon") or "")
    existing = db.get_streamer_topic(user_id, twitch_uid) if twitch_uid else None

    if want and not await prem.has_feature(
        context.bot,
        db,
        user_id,
        "advanced_mode",
        channel=_wizard_channel(context),
    ):
        return await _streamer_topic_premium_upsell(update, context, lang=lang)

    await query.answer()

    if not want:
        had_thread = bool(existing and existing.get("message_thread_id"))
        was_enabled = bool(existing and existing.get("enabled"))
        if had_thread and was_enabled:
            await query.edit_message_text(
                t("dest_streamer_topic_delete_ask", lang),
                reply_markup=dest_streamer_topic_delete_keyboard(lang),
            )
            return _wz()["DEST_STREAMER_TOPIC"]
        if existing:
            db.set_streamer_topic_enabled(user_id, twitch_uid, False)
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return await _finish_subscription(
            update, context, user_id, user_id, None
        )

    from dm_topics import (
        STREAMER_TOPIC_LIMIT,
        ensure_all_user_topics,
        ensure_bot_topic_settings,
        ensure_streamer_topic,
        streamer_topic_can_enable,
    )

    if not streamer_topic_can_enable(db, user_id, twitch_uid):
        await context.bot.send_message(
            reply_chat_id(update),
            t("dest_streamer_topic_limit", lang, limit=STREAMER_TOPIC_LIMIT),
        )
        return await _go_streamer_topic_prompt(
            update, context, lang, edit_query=query
        )

    await ensure_bot_topic_settings(context.bot)
    if not db.is_topics_enabled(user_id):
        created = await ensure_all_user_topics(
            context.bot, db, user_id, lang=lang
        )
        if created == 0:
            await query.edit_message_text(
                t("topics_support_create_failed", lang),
                reply_markup=dest_streamer_topic_keyboard(
                    lang,
                    enabled=True,
                    icon_emoji=icon,
                ),
            )
            return _wz()["DEST_STREAMER_TOPIC"]
        db.set_topics_enabled(user_id, True)

    thread_id = await ensure_streamer_topic(
        context.bot,
        db,
        user_id,
        twitch_uid,
        twitch_login=login,
        icon_emoji=icon or None,
        lang=lang,
    )
    if thread_id is None:
        await query.edit_message_text(
            t("dest_streamer_topic_create_failed", lang),
            reply_markup=dest_streamer_topic_keyboard(
                lang, enabled=True, icon_emoji=icon
            ),
        )
        return _wz()["DEST_STREAMER_TOPIC"]

    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    return await _finish_subscription(
        update, context, user_id, user_id, None
    )


async def receive_dest_streamer_topic_icon(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from dm_topics import extract_topic_emoji, icon_custom_emoji_id_for_emoji

    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    emoji = extract_topic_emoji(text)
    if not emoji:
        await update.effective_message.reply_text(
            t("dest_streamer_topic_icon_ask", lang),
            reply_markup=dest_streamer_topic_icon_keyboard(lang),
        )
        _set_wizard_back(context, _wz()["DEST_STREAMER_TOPIC_ICON"])
        return _wz()["DEST_STREAMER_TOPIC_ICON"]

    context.user_data["streamer_topic_icon"] = emoji
    custom = await icon_custom_emoji_id_for_emoji(context.bot, emoji)
    note_key = (
        "dest_streamer_topic_icon_ok"
        if custom
        else "dest_streamer_topic_icon_fallback"
    )
    await update.effective_message.reply_text(t(note_key, lang, emoji=emoji))
    return await _go_streamer_topic_prompt(update, context, lang)


async def _parse_dest_input(
    bot,
    message,
    dest_type: str,
    lang: str,
) -> tuple[int | None, int | None, str | None]:
    text = (message.text or message.caption or "").strip()

    # Invite links (https://t.me/+… / https://t.me/joinchat/…) cannot be
    # resolved to a chat id by the bot — reject explicitly instead of a
    # generic hint.
    if is_telegram_invite_link(text) or parse_telegram_invite_link(text):
        return None, None, t("dest_invite_link_not_supported", lang)

    topic = parse_telegram_topic_link(text)
    if topic:
        try:
            chat_id, thread_id = await _resolve_from_topic_link(bot, topic)
            return chat_id, thread_id, None
        except (BadRequest, Forbidden):
            return None, None, t("group_not_found", lang)

    fwd_chat, fwd_thread = _extract_forward_chat(message)
    if fwd_chat is not None:
        return fwd_chat, fwd_thread, None

    public_username = None
    if text.startswith("@"):
        public_username = text
    else:
        bare = parse_telegram_public_chat_link(text)
        if bare:
            public_username = f"@{bare}"
    if public_username:
        try:
            chat = await bot.get_chat(public_username)
            return chat.id, None, None
        except (BadRequest, Forbidden):
            if dest_type == "chat":
                key = "dest_not_found_chat"
            elif dest_type == "channel":
                key = "dest_not_found_channel"
            else:
                key = "dest_not_found_group"
            return None, None, t(key, lang)

    if text and re.fullmatch(r"-?\d+", text):
        return int(text), None, None

    if message.forward_origin:
        return None, None, t("fwd_from_dm", lang)

    if dest_type == "chat":
        hint_key = "dest_hint_chat"
    elif dest_type == "group":
        hint_key = "dest_hint_group"
    else:
        hint_key = "dest_hint_channel"
    return None, None, t(hint_key, lang)

async def _bind_telegram_dest(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    thread_id: int | None,
    expected: str,
) -> int:
    """Validate + test-send to a Telegram channel/group; wait for bot if needed."""
    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    dest_type = expected or context.user_data.get("dest_type", "") or "chat"

    try:
        chat = await context.bot.get_chat(chat_id)
    except (BadRequest, Forbidden):
        key = (
            "bot_no_channel"
            if dest_type == "channel"
            else "bot_no_group"
            if dest_type == "group"
            else "bot_no_chat"
        )
        await message.reply_text(t(key, lang))
        context.user_data["pending_dest_wait"] = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "user_id": update.effective_user.id,
        }
        _note_dest_bind_block(context, "bot_not_added", chat_id)
        _schedule_dest_bind_ttl(context, update.effective_user.id)
        await message.reply_text(t("dest_waiting_bot", lang))
        return _wz()["DEST_CHAT"]

    if dest_type == "channel" and chat.type != ChatType.CHANNEL:
        await message.reply_text(t("not_a_channel", lang))
        return _wz()["DEST_CHAT"]
    if dest_type == "group" and chat.type not in (
        ChatType.GROUP,
        ChatType.SUPERGROUP,
    ):
        await message.reply_text(t("not_a_group", lang))
        return _wz()["DEST_CHAT"]
    if dest_type in ("chat", ""):
        if chat.type == ChatType.CHANNEL:
            context.user_data["dest_type"] = "channel"
            dest_type = "channel"
        elif chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            context.user_data["dest_type"] = "group"
            dest_type = "group"
        else:
            await message.reply_text(t("not_a_chat", lang))
            return _wz()["DEST_CHAT"]

    db: Database = context.application.bot_data["db"]
    can_manage = await _user_may_publish_to_chat(
        context.bot, db, chat_id, update.effective_user.id
    )
    if can_manage is None:
        await message.reply_text(t("bot_cannot_verify_admin", lang))
        context.user_data["pending_dest_wait"] = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "user_id": update.effective_user.id,
        }
        _note_dest_bind_block(context, "bot_not_added", chat_id)
        _schedule_dest_bind_ttl(context, update.effective_user.id)
        await message.reply_text(t("dest_waiting_bot", lang))
        return _wz()["DEST_CHAT"]
    if not can_manage:
        await message.reply_text(t("dest_not_admin", lang))
        return _wz()["DEST_CHAT"]

    from handlers.delivery import test_fail_user_text

    err = await _send_test(
        context.bot, chat_id, thread_id, t("test_ok", lang), db=db
    )
    if err is not None:
        context.user_data["pending_dest_wait"] = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "user_id": update.effective_user.id,
        }
        _note_dest_bind_block(context, "no_publish_rights", chat_id)
        _schedule_dest_bind_ttl(context, update.effective_user.id)
        await message.reply_text(test_fail_user_text(err, lang))
        await message.reply_text(t("dest_waiting_bot", lang))
        return _wz()["DEST_CHAT"]

    context.user_data["dest_type"] = dest_type
    context.user_data["pending_chat_id"] = chat_id
    context.user_data["pending_thread_id"] = thread_id
    context.user_data["discord_webhook"] = ""
    context.user_data["webhook_url"] = ""
    context.user_data["webhook_secret"] = ""
    _clear_dest_bind_tracking(context, user_id=update.effective_user.id)
    context.user_data.pop("pending_dest_wait", None)
    context.user_data.pop("pending_dest_add", None)
    await context.bot.send_message(
        reply_chat_id(update),
        "✓",
        reply_markup=_menu(lang, update.effective_user.id),
    )
    return await _continue_after_dest_bound(update, context, lang)


async def receive_dest_chat_shared(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    message = update.effective_message
    shared = message.chat_shared if message else None
    if shared is None:
        return _wz()["DEST_CHAT"]
    lang = _user_lang(context, update.effective_user.id)
    for_channel = bool(context.user_data.get("request_chat_for_channel"))
    expected = "channel" if for_channel else "group"
    return await _bind_telegram_dest(
        update,
        context,
        chat_id=int(shared.chat_id),
        thread_id=None,
        expected=expected,
    )


DEST_BIND_START_PAYLOAD = "bind"


def _sync_main_conv_state(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, state: int
) -> None:
    """Update ConversationHandler state after out-of-band dest bind (my_chat_member / group /start)."""
    conv = context.application.bot_data.get("main_conv")
    if conv is None:
        return
    try:
        key = (int(user_id), int(user_id))
        if key not in conv._conversations:
            return
        if state == ConversationHandler.END:
            conv._conversations.pop(key, None)
        else:
            conv._conversations[key] = state
    except Exception:
        logger.exception(
            "Failed to sync wizard conversation state user_id=%s state=%s",
            user_id,
            state,
        )


async def try_handle_group_dest_bind_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Handle ``/start bind`` in a group/channel when Add-bot deep link finds an existing membership.

    ``startgroup=bind`` does not fire ``my_chat_member`` if the bot is already in the chat;
    Telegram posts ``/start@bot bind`` instead. Complete ``pending_dest_add`` from that.
    """
    from bot_helpers import delete_chat_message

    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if chat is None or user is None or message is None:
        return False
    if chat.type == ChatType.PRIVATE:
        return False
    text = (message.text or message.caption or "").strip()
    if not text:
        return False
    parts = text.split()
    cmd = parts[0].split("@", 1)[0].lower()
    if cmd != "/start":
        return False
    payload = parts[1] if len(parts) > 1 else ""
    if payload != DEST_BIND_START_PAYLOAD:
        return False
    handled = await retry_pending_dest_wait(
        context, int(chat.id), actor_user_id=int(user.id)
    )
    if not handled:
        return False
    try:
        await delete_chat_message(
            context.bot, chat.id, message.message_id, kind="user_command"
        )
    except (BadRequest, Forbidden):
        pass
    except Exception:
        logger.exception(
            "Failed to delete group /start bind command chat_id=%s", chat.id
        )
    return True


async def retry_pending_dest_wait(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, *, actor_user_id: int | None
) -> bool:
    """Retry destination bind after bot joins the chat. Returns True if handled."""
    user_id = int(actor_user_id or 0)

    def _wizard_ud(uid: int) -> dict:
        # my_chat_member is in the group/channel — prefer the actor's private
        # user_data from the application map; fall back to context.user_data
        # (tests / same-chat updates).
        if uid:
            try:
                candidate = context.application.user_data[uid]
            except Exception:
                candidate = None
            if isinstance(candidate, dict):
                return candidate
        data = context.user_data
        return data if isinstance(data, dict) else {}

    ud = _wizard_ud(user_id)
    pending = ud.get("pending_dest_wait")
    pending_add = ud.get("pending_dest_add")
    matched_wait = bool(
        pending and int(pending.get("chat_id") or 0) == int(chat_id)
    )
    if matched_wait:
        user_id = int(pending.get("user_id") or user_id or 0)
        thread_id = pending.get("thread_id")
        ud = _wizard_ud(user_id)
    elif pending_add:
        user_id = int(pending_add.get("user_id") or user_id or 0)
        thread_id = None
        ud = _wizard_ud(user_id)
        pending_add = ud.get("pending_dest_add") or pending_add
    else:
        return False
    if not user_id:
        return False
    lang = _user_lang(context, user_id)
    dest_type = str(
        ud.get("dest_type")
        or (
            "channel"
            if ud.get("request_chat_for_channel")
            or (pending_add or {}).get("for_channel")
            else "group"
        )
    )
    db: Database = context.application.bot_data["db"]
    from handlers.delivery import test_fail_user_text

    try:
        chat = await context.bot.get_chat(chat_id)
    except (BadRequest, Forbidden):
        return False
    if dest_type == "channel" and chat.type != ChatType.CHANNEL:
        return False
    if dest_type == "group" and chat.type not in (
        ChatType.GROUP,
        ChatType.SUPERGROUP,
    ):
        return False

    can_manage = await _user_may_publish_to_chat(
        context.bot, db, chat_id, user_id
    )
    if not can_manage:
        # No Update here (bot-joined-chat retry) — intentional owner DM.
        await context.bot.send_message(chat_id=user_id, text=t("dest_not_admin", lang))
        return False

    err = await _send_test(
        context.bot, chat_id, thread_id, t("test_ok", lang), db=db
    )
    if err is not None:
        # Keep waiting: rights may still settle after startgroup/startchannel.
        ud["pending_dest_wait"] = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "user_id": user_id,
        }
        note_ctx = SimpleNamespace(
            application=context.application,
            user_data=ud,
            job_queue=getattr(context.application, "job_queue", None),
        )
        _note_dest_bind_block(note_ctx, "no_publish_rights", chat_id)
        _schedule_dest_bind_ttl(note_ctx, user_id)
        await context.bot.send_message(
            chat_id=user_id, text=test_fail_user_text(err, lang)
        )
        await context.bot.send_message(
            chat_id=user_id, text=t("dest_waiting_bot", lang)
        )
        return True

    ud["dest_type"] = dest_type
    ud["pending_chat_id"] = chat_id
    ud["pending_thread_id"] = thread_id
    ud["discord_webhook"] = ""
    ud["webhook_url"] = ""
    ud["webhook_secret"] = ""
    clear_ctx = SimpleNamespace(
        application=context.application,
        user_data=ud,
        job_queue=getattr(context.application, "job_queue", None),
    )
    _clear_dest_bind_tracking(clear_ctx, user_id=user_id)
    ud.pop("pending_dest_wait", None)
    ud.pop("pending_dest_add", None)
    # Keep context.user_data in sync when it already is the actor's mapping.
    if context.user_data is not ud:
        context.user_data.update(
            {
                k: ud[k]
                for k in (
                    "dest_type",
                    "pending_chat_id",
                    "pending_thread_id",
                    "discord_webhook",
                    "webhook_url",
                    "webhook_secret",
                    "dest_early_set",
                    "dest_phase",
                )
                if k in ud
            }
        )
        context.user_data.pop("pending_dest_wait", None)
        context.user_data.pop("pending_dest_add", None)
        _clear_dest_bind_tracking(context, user_id=user_id)
    await context.bot.send_message(
        chat_id=user_id, text="✓", reply_markup=_menu(lang, user_id)
    )
    # Use a thin namespace so helpers that read context.user_data see wizard state.
    class _Ctx:
        application = context.application
        bot = context.bot
        user_data = ud
        chat_data = context.chat_data

    bind_ctx = _Ctx()
    if ud.get("dest_phase") == "early":
        ud["dest_early_set"] = True
        await context.bot.send_message(
            chat_id=user_id,
            text=t("new_sub_prompt", lang),
            reply_markup=_wizard(lang, back=True),
        )
        _sync_main_conv_state(context, user_id, _wz()["CHANNEL"])
        return True
    # Final phase: finish with saved destination.
    ud["dest_phase"] = "final"

    class _User:
        id = user_id

    class _Chat:
        id = user_id
        type = "private"

    class _Msg:
        chat_id = user_id

        async def reply_text(self, *a, **k):
            text = a[0] if a else k.get("text", "")
            await context.bot.send_message(chat_id=user_id, text=text, **{
                kk: vv for kk, vv in k.items() if kk != "text"
            })

    class _Upd:
        effective_user = _User()
        effective_chat = _Chat()
        effective_message = _Msg()
        callback_query = None

    next_state = await _prompt_delete_old(_Upd(), bind_ctx, lang)  # type: ignore[arg-type]
    _sync_main_conv_state(context, user_id, next_state)
    return True


async def receive_dest_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    raw_text = (message.text or message.caption or "").strip()
    # Slash commands and menu buttons are handled elsewhere (e.g. open_other_menu
    # sends "finish setup first"); do not also turn them into a dest error.
    if raw_text.startswith("/"):
        if raw_text.split()[0].lower() in ("/cancel", "/cancel@" + context.bot.username.lower() if context.bot.username else "/cancel"):
            return await cancel(update, context)
        return _wz()["DEST_CHAT"]
    if is_menu_button(raw_text) or raw_text in all_wizard_nav_buttons() or raw_text in all_btn_texts(
        "wizard_cancel"
    ) or raw_text in all_btn_texts("wizard_back"):
        return _wz()["DEST_CHAT"]

    dest_type = context.user_data.get("dest_type", "")

    if dest_type == "discord":
        return await _receive_discord_webhook(update, context)
    if dest_type == "max":
        return await _receive_max_link_code(update, context)
    if dest_type == "vk":
        return await _receive_vk_token(update, context)
    if dest_type == "webhook":
        return await _receive_outbound_webhook(update, context)

    chat_id, thread_id, error = await _parse_dest_input(
        context.bot, message, dest_type or "chat", lang
    )
    if error:
        raw = (message.text or message.caption or "").strip()
        if is_telegram_invite_link(raw) or parse_telegram_invite_link(raw):
            await message.reply_text(
                error, reply_markup=wizard_nav_inline(lang)
            )
        else:
            await message.reply_text(error)
        return _wz()["DEST_CHAT"]
    if chat_id is None:
        await message.reply_text(t("chat_not_determined", lang))
        return _wz()["DEST_CHAT"]

    return await _bind_telegram_dest(
        update,
        context,
        chat_id=chat_id,
        thread_id=thread_id,
        expected=dest_type or "chat",
    )


async def _receive_vk_token(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Receive a VK community token, resolve the community, post a test wall record."""
    import vk_api

    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    raw = (message.text or message.caption or "").strip()
    token = vk_api.normalize_token(raw)
    if not token:
        await message.reply_text(t("vk_invalid_token", lang))
        return _wz()["DEST_CHAT"]
    try:
        community = await asyncio.to_thread(vk_api.resolve_community, token)
        group_id = int(community.get("id") or 0)
        if group_id <= 0:
            raise vk_api.VkApiError("community id missing")
        await asyncio.to_thread(
            vk_api.post_wall, token, group_id, t("vk_setup_sample", lang)
        )
    except Exception as exc:
        logger.warning("VK wall setup failed: %s", exc)
        await message.reply_text(t("vk_test_failed", lang))
        return _wz()["DEST_CHAT"]

    # The message contains a secret token; remove it when Telegram allows it.
    try:
        await message.delete()
    except Exception:
        pass

    context.user_data["dest_type"] = "vk"
    context.user_data["discord_webhook"] = ""
    context.user_data["webhook_url"] = ""
    context.user_data["webhook_secret"] = token
    context.user_data["webhook_secret_plain"] = ""
    context.user_data["pending_chat_id"] = group_id
    context.user_data["pending_thread_id"] = None
    context.user_data["pin_message"] = False
    context.user_data["adv_want_pin"] = False
    context.user_data["delete_previous"] = False
    context.user_data["notify_delete_fail"] = False
    return await _continue_after_dest_bound(update, context, lang)


async def _receive_discord_webhook(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import discord_webhook as dwh

    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    raw = (message.text or message.caption or "").strip()
    url = dwh.normalize_webhook_url(raw)
    if not url:
        await message.reply_text(t("discord_invalid_url", lang))
        return _wz()["DEST_CHAT"]

    # Connectivity probe only (post + delete). Lasting sample goes out after save.
    err = await asyncio.to_thread(
        dwh.test_webhook, url, text=t("discord_test_ok", lang)
    )
    if err is not None:
        await message.reply_text(t("discord_test_failed", lang))
        return _wz()["DEST_CHAT"]

    context.user_data["discord_webhook"] = url
    context.user_data["webhook_url"] = ""
    context.user_data["webhook_secret"] = ""
    context.user_data["pending_chat_id"] = 0
    context.user_data["pending_thread_id"] = None
    context.user_data["pin_message"] = False
    context.user_data["adv_want_pin"] = False
    return await _continue_after_dest_bound(update, context, lang)


async def _bind_max_destination(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    dest,
    link_code: str | None = None,
) -> int:
    """Finish wizard with dest_type=max (peer = Max user or chat id)."""
    import max_bot
    import max_api

    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    user_id, chat_id = max_bot.peer_ids_for_destination(dest)
    peer = int(user_id or chat_id or 0)
    if peer <= 0:
        await message.reply_text(t("max_invalid_code", lang))
        return _wz()["DEST_CHAT"]
    try:
        await asyncio.to_thread(
            max_bot.send_plain_to_destination, dest, t("max_setup_sample", lang)
        )
    except max_api.MaxApiError:
        await message.reply_text(t("max_test_failed", lang))
        return _wz()["DEST_CHAT"]
    except Exception:
        logger.exception("Max setup sample failed peer=%s kind=%s", peer, dest.kind)
        await message.reply_text(t("max_test_failed", lang))
        return _wz()["DEST_CHAT"]

    if link_code:
        db: Database = context.application.bot_data["db"]
        db.consume_max_link_code(link_code)

    context.user_data["dest_type"] = "max"
    context.user_data["discord_webhook"] = ""
    # Store public_id so delivery can resolve kind (dm vs chat/channel).
    context.user_data["webhook_url"] = str(dest.public_id or "")
    context.user_data["webhook_secret"] = ""
    context.user_data["webhook_secret_plain"] = ""
    context.user_data["pending_chat_id"] = peer
    context.user_data["pending_thread_id"] = None
    context.user_data["pin_message"] = False
    context.user_data["adv_want_pin"] = False
    context.user_data["delete_previous"] = False
    context.user_data["notify_delete_fail"] = False
    if _dest_phase_is_early(context):
        return await _continue_after_dest_bound(
            update, context, _user_lang(context, update.effective_user.id)
        )
    return await _finish_subscription(
        update,
        context,
        update.effective_user.id,
        peer,
        None,
    )


async def _receive_max_link_code(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import max_bot

    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    raw = (message.text or message.caption or "").strip()
    db: Database = context.application.bot_data["db"]
    dest, err_key, code = max_bot.resolve_link_code(db, raw)
    if err_key or dest is None or not code:
        await message.reply_text(t(err_key or "max_invalid_code", lang))
        return _wz()["DEST_CHAT"]
    return await _bind_max_destination(
        update,
        context,
        dest=dest,
        link_code=code,
    )


async def _receive_outbound_webhook(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import max_bot
    import outbound_webhook as owh

    message = update.effective_message
    lang = _user_lang(context, update.effective_user.id)
    raw = (message.text or message.caption or "").strip()
    url = owh.normalize_webhook_url(raw)
    if not url:
        await message.reply_text(t("webhook_invalid_url", lang))
        return _wz()["DEST_CHAT"]

    db: Database = context.application.bot_data["db"]
    # Our Max ingest URL: bind as dest_type=max (generated webhook secret would 401).
    max_pid = max_bot.our_ingest_public_id_from_url(url)
    if max_pid:
        dest = db.get_max_destination_by_public_id(max_pid)
        if dest is None or not dest.enabled or dest.kind != "dm":
            await message.reply_text(t("max_ingest_unknown", lang))
            return _wz()["DEST_CHAT"]
        return await _bind_max_destination(update, context, dest=dest)

    secret = owh.generate_secret()
    err = await asyncio.to_thread(
        owh.test_webhook, url, secret=secret, text=t("webhook_test_ok", lang)
    )
    if err is not None:
        await message.reply_text(t("webhook_test_failed", lang))
        return _wz()["DEST_CHAT"]

    context.user_data["webhook_url"] = url
    context.user_data["webhook_secret"] = secret
    context.user_data["webhook_secret_plain"] = secret
    context.user_data["discord_webhook"] = ""
    context.user_data["pending_chat_id"] = 0
    context.user_data["pending_thread_id"] = None
    context.user_data["pin_message"] = False
    context.user_data["adv_want_pin"] = False
    context.user_data["delete_previous"] = False
    context.user_data["notify_delete_fail"] = False
    if _dest_phase_is_early(context):
        return await _continue_after_dest_bound(
            update, context, _user_lang(context, update.effective_user.id)
        )
    return await _finish_subscription(
        update,
        context,
        update.effective_user.id,
        0,
        None,
    )


async def _post_discord_setup_sample(
    *,
    bot,
    db: Database,
    sub: Subscription,
    lang: str,
    twitch: TwitchClient | None = None,
) -> None:
    """Post lasting Discord setup confirmation via full delivery (text + image + buttons)."""
    from handlers.delivery import _send_discord_notification

    # Confirmation copy; image/buttons still come from saved subscription settings.
    text = t("discord_setup_sample", lang)
    # is_scheduled_repeat: no cooldown / repeat jobs for the setup sample.
    await _send_discord_notification(
        bot,
        db,
        sub,
        text,
        alert_type="live",
        stream={"game_name": "Just Chatting"},
        twitch=twitch,
        parse_mode=None,
        job_queue=None,
        is_scheduled_repeat=True,
    )


async def _post_outbound_webhook_setup_sample(
    *,
    bot,
    db: Database,
    sub: Subscription,
    lang: str,
) -> None:
    """POST lasting setup sample to the user's outbound webhook."""
    from handlers.delivery import _send_outbound_webhook_notification

    await _send_outbound_webhook_notification(
        bot,
        db,
        sub,
        t("webhook_setup_sample", lang),
        alert_type="test",
        stream={"game_name": "Just Chatting"},
        parse_mode=None,
        job_queue=None,
        is_scheduled_repeat=True,
    )


async def _prompt_delete_old(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    if context.user_data.get("wizard_draft_finish"):
        # Draft finish: delete/pin stay as configured on the draft — no re-ask.
        user_id = update.effective_user.id
        chat_id = int(
            context.user_data.get("pending_chat_id")
            or context.user_data.get("dest_chat_id")
            or user_id
        )
        thread_id = context.user_data.get("pending_thread_id")
        return await _finish_wizard_draft(
            update, context, user_id, chat_id, thread_id
        )
    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id
    if not await prem.advanced_mode_on(context.bot, db, user_id, channel=_wizard_channel(context)):
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["delete_other_alerts"] = False
        context.user_data["pin_message"] = False
        chat_id = context.user_data.get("pending_chat_id", user_id)
        thread_id = context.user_data.get("pending_thread_id")
        return await _prompt_minutes_or_finish(
            update,
            context,
            _user_lang(context, user_id),
            user_id=user_id,
            chat_id=chat_id,
            thread_id=thread_id,
        )
    if context.user_data.get("advanced_options_done") and not context.user_data.get(
        "adv_want_delete"
    ):
        context.user_data["delete_previous"] = False
        context.user_data["notify_delete_fail"] = False
        context.user_data["delete_other_alerts"] = False
        chat_id = context.user_data.get("pending_chat_id", user_id)
        thread_id = context.user_data.get("pending_thread_id")
        return await _prompt_minutes_or_finish(
            update,
            context,
            _user_lang(context, user_id),
            user_id=user_id,
            chat_id=chat_id,
            thread_id=thread_id,
        )
    if not await prem.has_feature(
        context.bot, db, user_id, "delete_prev", channel=_wizard_channel(context)
    ):
        return await _show_premium_gate(
            update, context, feature="delete_old", first_step=False
        )
    # Extras checkbox already enabled delete — skip Yes/No.
    if context.user_data.get("advanced_options_done") and context.user_data.get(
        "adv_want_delete"
    ):
        context.user_data["delete_previous"] = True
        return await _continue_after_delete_old_yes(update, context, lang)
    text = _delete_old_prompt_text(context, lang)
    target = update.effective_message
    if target:
        await target.reply_text(
            text,
            reply_markup=delete_old_keyboard(lang),
        )
    else:
        await context.bot.send_message(
            reply_chat_id(update),
            text,
            reply_markup=delete_old_keyboard(lang),
        )
    _set_wizard_back(context, _wz()["DELETE_OLD"])
    return _wz()["DELETE_OLD"]


async def _continue_after_delete_old_yes(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """After delete_previous=True: finish (same-streamer prior alerts are deleted)."""
    context.user_data["notify_delete_fail"] = True
    context.user_data["delete_other_alerts"] = False
    chat_id = context.user_data.get("pending_chat_id")
    if chat_id is None:
        await context.bot.send_message(
            reply_chat_id(update),
            t("callback_stale", lang),
        )
        return _wz()["DELETE_OLD"]
    thread_id = context.user_data.get("pending_thread_id")
    return await _prompt_minutes_or_finish(
        update,
        context,
        lang,
        user_id=update.effective_user.id,
        chat_id=chat_id,
        thread_id=thread_id,
    )

def _delete_old_prompt_text(context: ContextTypes.DEFAULT_TYPE, lang: str) -> str:
    if context.user_data.get("alert_type") == "category":
        return t("delete_old_text_category", lang)
    return t("delete_old_text", lang)


def _wizard_pin_requested(context: ContextTypes.DEFAULT_TYPE) -> bool:
    return bool(
        context.user_data.get("pin_message")
        or context.user_data.get("adv_want_pin")
    )


async def _prompt_minutes_or_finish(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    user_id: int,
    chat_id: int,
    thread_id,
) -> int:
    """Ask delete/pin minutes when those options are on, else finish."""
    data = context.user_data
    if data.get("delete_previous") and "delete_previous_after_minutes" not in data:
        return await _go_delete_age_minutes_prompt(update, context, lang)
    if _wizard_pin_requested(context) and "pin_unpin_after_minutes" not in data:
        return await _go_pin_unpin_minutes_prompt(update, context, lang)
    return await _finish_subscription(
        update, context, user_id, chat_id, thread_id
    )


async def _go_delete_age_minutes_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    from bot import _delete_age_current_label

    prompt = t(
        "edit_delete_age_prompt",
        lang,
        current=_delete_age_current_label(2820, lang),
    )
    await context.bot.send_message(
        reply_chat_id(update),
        prompt,
        reply_markup=_wizard(lang),
        parse_mode=ParseMode.HTML,
    )
    _set_wizard_back(context, _wz()["DELETE_AGE_MINUTES"])
    return _wz()["DELETE_AGE_MINUTES"]


async def _go_pin_unpin_minutes_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    from bot import _pin_unpin_current_label

    prompt = t(
        "edit_pin_unpin_prompt",
        lang,
        current=_pin_unpin_current_label(-1, lang),
    )
    await context.bot.send_message(
        reply_chat_id(update),
        prompt,
        reply_markup=_wizard(lang),
        parse_mode=ParseMode.HTML,
    )
    _set_wizard_back(context, _wz()["PIN_UNPIN_MINUTES"])
    return _wz()["PIN_UNPIN_MINUTES"]


async def _after_wizard_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    chat_id = context.user_data.get("pending_chat_id")
    if chat_id is None:
        await context.bot.send_message(
            reply_chat_id(update),
            t("callback_stale", lang),
        )
        return ConversationHandler.END
    return await _prompt_minutes_or_finish(
        update,
        context,
        lang,
        user_id=update.effective_user.id,
        chat_id=chat_id,
        thread_id=context.user_data.get("pending_thread_id"),
    )


async def receive_wizard_delete_age_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["DELETE_AGE_MINUTES"]
    if not raw.isdigit():
        await update.effective_message.reply_text(
            t("minutes_zero_or_positive_invalid", lang)
        )
        return _wz()["DELETE_AGE_MINUTES"]
    context.user_data["delete_previous_after_minutes"] = int(raw)
    return await _after_wizard_minutes(update, context, lang)


async def receive_wizard_pin_unpin_minutes(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _wz()["PIN_UNPIN_MINUTES"]
    if raw != "-1" and not raw.isdigit():
        await update.effective_message.reply_text(t("minutes_pin_invalid", lang))
        return _wz()["PIN_UNPIN_MINUTES"]
    context.user_data["pin_unpin_after_minutes"] = -1 if raw == "-1" else int(raw)
    return await _after_wizard_minutes(update, context, lang)


async def receive_delete_old(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    delete_previous = query.data.endswith(":1")
    context.user_data["delete_previous"] = delete_previous
    chat_id = context.user_data.get("pending_chat_id")
    if chat_id is None:
        await context.bot.send_message(
            reply_chat_id(update),
            t("callback_stale", lang),
        )
        return _wz()["DELETE_OLD"]
    if not delete_previous:
        context.user_data["notify_delete_fail"] = False
        context.user_data["delete_other_alerts"] = False
        thread_id = context.user_data.get("pending_thread_id")
        return await _prompt_minutes_or_finish(
            update,
            context,
            lang,
            user_id=query.from_user.id,
            chat_id=chat_id,
            thread_id=thread_id,
        )
    return await _continue_after_delete_old_yes(update, context, lang)

async def receive_delete_fail_notify(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Legacy callback from removed wizard step — always notify and finish."""
    query = update.callback_query
    await query.answer()
    context.user_data["notify_delete_fail"] = True
    chat_id = context.user_data["pending_chat_id"]
    thread_id = context.user_data.get("pending_thread_id")
    return await _prompt_minutes_or_finish(
        update,
        context,
        _user_lang(context, query.from_user.id),
        user_id=query.from_user.id,
        chat_id=chat_id,
        thread_id=thread_id,
    )

def _wizard_draft_notify_flags(alert_type: str) -> dict:
    """notify_on_* flags for a create-wizard draft (mirrors _finish_subscription)."""
    if alert_type == "end":
        return {
            "notify_on_live": False,
            "notify_on_end": True,
            "notify_on_category_change": False,
            "notify_on_drops": False,
        }
    if alert_type == "category":
        return {
            "notify_on_live": False,
            "notify_on_end": False,
            "notify_on_category_change": True,
            "notify_on_drops": False,
        }
    if alert_type == "upcoming":
        return {
            "notify_on_live": False,
            "notify_on_end": False,
            "notify_on_category_change": False,
            "notify_on_drops": False,
        }
    if alert_type == "drops":
        return {
            "notify_on_live": False,
            "notify_on_end": False,
            "notify_on_category_change": False,
            "notify_on_drops": True,
        }
    return {
        "notify_on_live": True,
        "notify_on_end": False,
        "notify_on_category_change": False,
        "notify_on_drops": False,
    }


def _wizard_draft_dest_kwargs(data: dict) -> dict:
    """Destination columns for a create-wizard draft (unset when not ready)."""
    dest_type = str(data.get("dest_type") or "").strip()
    if not dest_type or dest_type == "unset" or not _wizard_dest_ready(data):
        return {
            "dest_type": "unset",
            "chat_id": 0,
            "thread_id": None,
            "discord_webhook": "",
            "webhook_url": "",
            "webhook_secret": "",
        }
    chat_id = int(
        data.get("pending_chat_id") or data.get("dest_chat_id") or 0
    )
    thread_id = data.get("pending_thread_id")
    discord_webhook = (
        str(data.get("discord_webhook") or "").strip()
        if dest_type == "discord"
        else ""
    )
    webhook_url = (
        str(data.get("webhook_url") or "").strip()
        if dest_type in ("webhook", "max")
        else ""
    )
    webhook_secret = (
        str(data.get("webhook_secret") or "").strip()
        if dest_type in ("webhook", "vk")
        else ""
    )
    if dest_type in ("discord", "webhook", "unset"):
        chat_id = 0
        thread_id = None
    elif dest_type in ("max", "vk"):
        thread_id = None
    return {
        "dest_type": dest_type,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "discord_webhook": discord_webhook,
        "webhook_url": webhook_url,
        "webhook_secret": webhook_secret,
    }


async def _create_wizard_draft_sub(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner_id: int,
    db: Database,
    lang: str,
) -> int | None:
    """Persist the post-template settings as a paused wizard draft (enabled=False)."""
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    data = context.user_data
    if len(_subs_for_owner(db, owner_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        await context.bot.send_message(
            reply_chat_id(update),
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER),
            reply_markup=_menu(lang, owner_id),
        )
        return None
    alert_type = str(data.get("alert_type") or "")
    flags = _wizard_draft_notify_flags(alert_type)
    dest = _wizard_draft_dest_kwargs(data)
    sub_id = db.add_subscription(
        owner_id=owner_id,
        twitch_username=str(data.get("twitch_username") or ""),
        twitch_user_id=str(data.get("twitch_user_id") or ""),
        message_template=str(data.get("message_template") or ""),
        dest_type=dest["dest_type"],
        chat_id=int(dest["chat_id"] or 0),
        thread_id=dest["thread_id"],
        disable_link_preview=bool(data.get("disable_link_preview")),
        disable_notification=bool(
            data.get("disable_notification") or data.get("adv_want_silent")
        ),
        manual_template=bool(data.get("manual_template")),
        end_stream_stats=bool(data.get("end_stream_stats")),
        end_edit_live_alert=bool(data.get("end_edit_live_alert")),
        strip_name_mentions=bool(data.get("strip_name_mentions")),
        enabled=False,
        schedule_reminder_configured=alert_type == "upcoming",
        notify_on_live=flags["notify_on_live"],
        notify_on_end=flags["notify_on_end"],
        notify_on_category_change=flags["notify_on_category_change"],
        notify_on_drops=flags["notify_on_drops"],
        drops_game_id=str(data.get("drops_game_id") or ""),
        is_demo=demo_mode.is_active(owner_id),
        use_stream_defaults=bool(data.get("use_stream_defaults")),
        discord_webhook=dest["discord_webhook"],
        webhook_url=dest["webhook_url"],
        webhook_secret=dest["webhook_secret"],
        stream_platform=str(data.get("stream_platform") or "twitch"),
        stream_url=str(data.get("stream_url") or ""),
        wizard_draft=True,
    )
    context.user_data["edit_sub_id"] = sub_id
    context.user_data.setdefault("alert_type", alert_type or "live")
    return sub_id


async def show_wizard_draft_editor(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    sub_id: int,
    lang: str | None = None,
    edit_query=None,
) -> int:
    """Post-template settings screen for a mid-create wizard draft."""
    from i18n import wizard_editor_prompt_html

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    lang = lang or _user_lang(context, owner_id)
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not getattr(sub, "wizard_draft", False):
        await context.bot.send_message(
            reply_chat_id(update), t("sub_not_found", lang), reply_markup=_menu(lang, owner_id)
        )
        return ConversationHandler.END
    show_adv = await prem.advanced_mode_on(
        context.bot, db, owner_id, channel=sub.twitch_username
    )
    markup = _edit_options_for_sub(sub, lang, show_advanced=show_adv, db=db)
    text = wizard_editor_prompt_html(lang)
    if edit_query is not None:
        try:
            await edit_query.edit_message_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return ConversationHandler.END
        except BadRequest:
            pass
    await context.bot.send_message(
        reply_chat_id(update),
        text,
        reply_markup=markup,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return ConversationHandler.END


async def _reshow_wizard_draft_root(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    sub_id: int,
    lang: str,
    edit_query=None,
) -> int:
    """Editor root («Что изменить?») for a wizard draft — keeps wizard rows."""
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not getattr(sub, "wizard_draft", False):
        return await show_wizard_draft_editor(
            update, context, sub_id=sub_id, lang=lang, edit_query=edit_query
        )
    show_adv = await prem.advanced_mode_on(
        context.bot, db, owner_id, channel=sub.twitch_username
    )
    text = _edit_menu_text(
        lang,
        sub_id=_owner_sub_number(db, owner_id, sub_id),
        username=sub.twitch_username,
        show_advanced=show_adv,
    )
    markup = _edit_options_for_sub(sub, lang, show_advanced=show_adv, db=db)
    if edit_query is not None:
        try:
            await edit_query.edit_message_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return ConversationHandler.END
        except BadRequest:
            pass
    await context.bot.send_message(
        reply_chat_id(update),
        text,
        reply_markup=markup,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return ConversationHandler.END


async def _go_wizard_draft_editor(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    sub_id = await _create_wizard_draft_sub(update, context, owner_id, db, lang)
    if sub_id is None:
        context.user_data.clear()
        return ConversationHandler.END
    return await show_wizard_draft_editor(
        update, context, sub_id=sub_id, lang=lang
    )


async def on_wizard_draft_silent(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Toggle «Тихие уведомления» on a create-wizard draft (group=0)."""
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    try:
        sub_id = int(str(query.data).split(":", 1)[1])
    except (IndexError, ValueError, TypeError):
        return
    sub = db.get_subscription(sub_id, query.from_user.id)
    if (
        not sub
        or not getattr(sub, "wizard_draft", False)
        or sub.dest_type in ("discord", "webhook", "max", "vk")
    ):
        await query.answer(t("sub_not_found", lang), show_alert=True)
        return
    db.update_subscription(
        sub_id, query.from_user.id, disable_notification=not sub.disable_notification
    )
    await _reshow_wizard_draft_root(
        update, context, sub_id=sub_id, lang=lang, edit_query=query
    )


async def on_wizard_draft_topic(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """«Топик стримера» row on the wizard screen → existing topic flow."""
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    try:
        sub_id = int(str(query.data).split(":", 1)[1])
    except (IndexError, ValueError, TypeError):
        return ConversationHandler.END
    sub = db.get_subscription(sub_id, query.from_user.id)
    if (
        not sub
        or not getattr(sub, "wizard_draft", False)
        or sub.dest_type not in ("dm", "unset")
    ):
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["twitch_username"] = sub.twitch_username
    context.user_data["twitch_user_id"] = sub.twitch_user_id
    context.user_data["message_template"] = sub.message_template
    context.user_data["wizard_draft_screen"] = True
    return await _go_streamer_topic_prompt(
        update, context, lang, edit_query=query
    )


def _wizard_draft_pending_upcoming(sub: Subscription) -> bool:
    """Upcoming draft still missing schedule_reminder_minutes (type derives from it)."""
    return (
        bool(getattr(sub, "wizard_draft", False))
        and not sub.notify_on_live
        and not sub.notify_on_end
        and not sub.notify_on_category_change
        and not sub.notify_on_drops
        and bool(sub.schedule_reminder_configured)
        and int(sub.schedule_reminder_minutes or 0) <= 0
    )


async def on_wizard_draft_finish(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """«Завершить редактирование»: bind destination if needed, then enable."""
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    try:
        sub_id = int(str(query.data).split(":", 1)[1])
    except (IndexError, ValueError, TypeError):
        return ConversationHandler.END
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    if not getattr(sub, "wizard_draft", False):
        # Live subscription: edits apply instantly — «finish» returns to the
        # subscription edit menu (special watch types keep their own menus).
        from db.models import (
            is_category_watch_sub,
            is_drops_sub,
            is_giveaway_watch_sub,
            is_release_watch_sub,
        )
        from handlers.subscriptions import _sub_in_current_mode, on_edit_pick

        if not _sub_in_current_mode(sub, query.from_user.id):
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if (
            is_category_watch_sub(sub)
            or is_drops_sub(sub)
            or is_release_watch_sub(sub)
            or is_giveaway_watch_sub(sub)
        ):
            return await on_edit_pick(update, context)
        context.user_data.clear()
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=sub.twitch_username
        )
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=sub.twitch_username,
                show_advanced=show_adv,
            ),
            reply_markup=_edit_options_for_sub(
                sub, lang, show_advanced=show_adv, db=db
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END
    if _wizard_draft_pending_upcoming(sub):
        # Upcoming alerts need schedule_reminder_minutes — collected later in
        # the editor («Когда отправлять»), not before the draft exists.
        await query.answer(t("wizard_draft_need_schedule", lang), show_alert=True)
        return await show_wizard_draft_editor(
            update, context, sub_id=sub_id, edit_query=query
        )
    context.user_data.clear()
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["twitch_username"] = sub.twitch_username
    context.user_data["twitch_user_id"] = sub.twitch_user_id
    context.user_data["message_template"] = sub.message_template
    from handlers.subscriptions import _alert_type_from_sub

    context.user_data["alert_type"] = _alert_type_from_sub(sub)
    context.user_data["wizard_draft_finish"] = True
    context.user_data["dest_phase"] = "final"
    if sub.destination_ready():
        return await _finish_wizard_draft(
            update,
            context,
            query.from_user.id,
            int(sub.chat_id or query.from_user.id),
            sub.thread_id,
        )
    return await _prompt_dest_step(
        update, context, lang, edit=True, phase="final"
    )


def _wizard_draft_save_dest(
    db: Database,
    sub_id: int,
    owner_id: int,
    data: dict,
    chat_id: int,
    thread_id: int | None,
) -> Subscription | None:
    """Persist a destination chosen during the wizard finish/topic flows."""
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not getattr(sub, "wizard_draft", False):
        return sub
    dest_type = str(data.get("dest_type") or "").strip()
    if not dest_type or dest_type == "unset" or sub.destination_ready():
        return sub
    if dest_type in ("discord", "webhook", "unset"):
        chat_id = 0
        thread_id = None
    elif dest_type in ("max", "vk"):
        thread_id = None
    discord_webhook = (
        str(data.get("discord_webhook") or "").strip()
        if dest_type == "discord"
        else ""
    )
    webhook_url = (
        str(data.get("webhook_url") or "").strip()
        if dest_type in ("webhook", "max")
        else ""
    )
    webhook_secret = (
        str(data.get("webhook_secret") or "").strip()
        if dest_type in ("webhook", "vk")
        else ""
    )
    if not db.update_subscription(
        sub_id,
        owner_id,
        dest_type=dest_type,
        chat_id=int(chat_id or 0),
        thread_id=thread_id,
        discord_webhook=discord_webhook,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
    ):
        return None
    return db.get_subscription(sub_id, owner_id)


async def _finish_wizard_draft(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner_id: int,
    chat_id: int,
    thread_id: int | None,
) -> int:
    """Enable a create-wizard draft: persist any new destination, gate, done."""
    from handlers.subscriptions import _alert_type_from_sub

    db: Database = context.application.bot_data["db"]
    lang = _user_lang(context, owner_id)
    data = dict(context.user_data)
    sub_id = int(data.get("edit_sub_id") or 0)
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not getattr(sub, "wizard_draft", False):
        await _notify_wizard_session_lost(update, context, lang, owner_id)
        context.user_data.clear()
        return ConversationHandler.END

    if str(data.get("dest_type") or "").strip() not in ("", "unset"):
        sub = _wizard_draft_save_dest(
            db, sub_id, owner_id, data, chat_id, thread_id
        )
        if sub is None:
            await context.bot.send_message(
                reply_chat_id(update),
                t("sub_not_found", lang),
                reply_markup=_menu(lang, owner_id),
            )
            context.user_data.clear()
            return ConversationHandler.END

    if not sub or not sub.destination_ready():
        logger.warning(
            "wizard draft finish without destination for %s sub=%s",
            owner_id,
            sub_id,
        )
        await _notify_wizard_session_lost(update, context, lang, owner_id)
        context.user_data.clear()
        return ConversationHandler.END

    can = await prem.may_enable_subscription_async(
        context.bot,
        db,
        owner_id,
        twitch_username=sub.twitch_username,
    )
    provisional = SimpleNamespace(
        notify_on_live=sub.notify_on_live,
        notify_on_end=sub.notify_on_end,
        notify_on_category_change=sub.notify_on_category_change,
        notify_on_drops=sub.notify_on_drops,
        schedule_reminder_configured=bool(sub.schedule_reminder_configured)
        or int(sub.schedule_reminder_minutes or 0) > 0,
        twitch_username=sub.twitch_username,
    )
    if can and not await prem.alert_type_entitled(
        context.bot, db, owner_id, provisional
    ):
        can = False
    db.clear_delivery_paused(sub_id, enabled=can)
    if can:
        db.update_subscription(sub_id, owner_id, wizard_draft=False)

    if int(sub.schedule_reminder_minutes or 0) > 0 or sub.notify_on_drops:
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)

    if sub.notify_on_collab and (sub.collab_message_template or "").strip():
        from handlers.collab import ensure_collab_for_subscription

        created = db.get_subscription_by_id(sub_id)
        if created is not None:
            err_key = ensure_collab_for_subscription(
                db, context.application.bot_data["twitch"], created
            )
            if err_key == "collab_login_mismatch":
                db.update_subscription(
                    sub_id,
                    owner_id,
                    notify_on_collab=False,
                    collab_message_template="",
                    collab_edit_previous=False,
                )
                await context.bot.send_message(
                    reply_chat_id(update), t("collab_login_mismatch", lang)
                )
            elif err_key and err_key != "collab_needs_oauth":
                await context.bot.send_message(
                    reply_chat_id(update), t(err_key, lang)
                )

    request_context.annotate(
        subscription_id=int(sub_id),
        subscription_action="create",
        alert_type=_alert_type_from_sub(sub) or "live",
        twitch_username=sub.twitch_username,
        dest_type=sub.dest_type,
    )
    analytics.capture(
        owner_id,
        "subscription_created",
        {
            "dest_type": sub.dest_type,
            "notify_on_live": sub.notify_on_live,
            "notify_on_end": sub.notify_on_end,
            "notify_on_category_change": sub.notify_on_category_change,
            "wizard_draft": True,
            "is_demo": demo_mode.is_active(owner_id),
        },
        send_feature_flags=True,
    )

    user_sub_num = _owner_sub_number(db, owner_id, sub_id)
    if can:
        text = t("wizard_draft_done", lang)
    else:
        text = t("sub_created_short", lang, sub_id=user_sub_num)
    from handlers.delivery import is_stream_setup_test_kind

    show_test = is_stream_setup_test_kind(_alert_type_from_sub(sub) or "live")
    markup = (
        setup_done_keyboard(sub_id, lang)
        if can and show_test
        else _menu(lang, owner_id)
    )
    await context.bot.send_message(
        reply_chat_id(update), text, reply_markup=markup
    )
    if not can:
        await context.bot.send_message(
            reply_chat_id(update),
            t("premium_created_disabled", lang, limit=prem.free_active_limit()),
            reply_markup=_menu(lang, owner_id),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def _finish_subscription(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner_id: int,
    chat_id: int,
    thread_id: int | None,
) -> int:
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(context, owner_id)
    data = dict(context.user_data)
    if data.get("wizard_draft_finish"):
        return await _finish_wizard_draft(
            update, context, owner_id, chat_id, thread_id
        )
    if data.get("wizard_draft_screen"):
        # Streamer-topic step from the wizard screen — back to the editor root.
        context.user_data.pop("wizard_draft_screen", None)
        draft_id = int(data.get("edit_sub_id") or 0)
        _wizard_draft_save_dest(db, draft_id, owner_id, data, chat_id, thread_id)
        return await _reshow_wizard_draft_root(
            update,
            context,
            sub_id=draft_id,
            lang=lang,
            edit_query=update.callback_query,
        )
    edit_sub_id = data.get("edit_sub_id")
    live_addon = bool(data.get("live_addon_pass"))
    # Leftover mid-create pause rows set edit_sub_id; that is still a create UX.
    wizard_edit = bool(data.get("wizard_edit")) and not live_addon
    dest_type = str(data.get("dest_type") or "").strip()
    if not dest_type or dest_type == "unset":
        logger.warning(
            "finish_subscription missing dest_type for %s keys=%s",
            owner_id,
            sorted(data.keys()),
        )
        await _notify_wizard_session_lost(update, context, lang, owner_id)
        context.user_data.clear()
        return ConversationHandler.END
    if not edit_sub_id and not (
        data.get("twitch_username")
        and data.get("twitch_user_id")
        and _wizard_has_template(data)
    ):
        missing = [
            key
            for key in ("twitch_username", "twitch_user_id", "message_template")
            if not data.get(key)
        ]
        logger.warning(
            "finish_subscription incomplete create for %s missing=%s "
            "use_stream_defaults=%s keys=%s",
            owner_id,
            missing,
            bool(data.get("use_stream_defaults")),
            sorted(data.keys()),
        )
        await _notify_wizard_session_lost(update, context, lang, owner_id)
        context.user_data.clear()
        return ConversationHandler.END
    delete_previous = (
        bool(data.get("delete_previous", False))
        and dest_type not in ("dm", "webhook", "max", "vk", "unset")
    )
    notify_delete_fail = delete_previous
    # Discord / outbound webhook / Max / VK cannot pin; keep pin off for DM too.
    pin_message = (
        bool(data.get("pin_message", False) or data.get("adv_want_pin", False))
        and dest_type not in ("dm", "discord", "webhook", "max", "vk", "unset")
    )
    disable_notification = bool(data.get("disable_notification")) and dest_type in (
        "dm",
        "chat",
        "channel",
        "group",
    )
    discord_webhook = (
        str(data.get("discord_webhook") or "").strip() if dest_type == "discord" else ""
    )
    outbound_webhook_url = (
        str(data.get("webhook_url") or "").strip()
        if dest_type in ("webhook", "max")
        else ""
    )
    outbound_webhook_secret = (
        str(data.get("webhook_secret") or "").strip()
        if dest_type in ("webhook", "vk")
        else ""
    )
    webhook_secret_plain = (
        str(data.get("webhook_secret_plain") or outbound_webhook_secret).strip()
        if dest_type == "webhook"
        else ""
    )
    if dest_type in ("discord", "webhook", "unset"):
        chat_id = 0
        thread_id = None
    elif dest_type == "max":
        # chat_id = Max peer (user_id for dm, chat_id for group/channel).
        # webhook_url holds max_destinations.public_id for kind lookup.
        thread_id = None
    elif dest_type == "vk":
        # chat_id = VK community id; webhook_secret holds the encrypted wall token.
        thread_id = None
    from alert_repeats import format_repeat_notify_minutes, parse_repeat_notify_minutes

    alert_type = str(data.get("alert_type") or "")
    repeat_notify_minutes = (
        format_repeat_notify_minutes(
            parse_repeat_notify_minutes(str(data.get("repeat_notify_minutes") or ""))
        )
        if alert_type in ("", "live") or not alert_type
        else ""
    )
    # Treat missing alert_type as live (wizard default).
    if alert_type and alert_type != "live":
        repeat_notify_minutes = ""
    block_overlap = (
        bool(data.get("block_overlap"))
        and dest_type not in ("dm", "discord", "webhook", "max", "vk", "unset")
        and alert_type in ("", "live")
    )
    block_repeat_when_last = (
        bool(data.get("block_repeat_when_last"))
        and dest_type not in ("dm", "discord", "webhook", "max", "vk", "unset")
        and alert_type in ("", "live")
    )
    if alert_type and alert_type != "live":
        block_overlap = False
        block_repeat_when_last = False
    notify_on_end = bool(data.get("notify_on_end", False)) or alert_type == "end"
    if alert_type == "end" and bool(data.get("end_stream_stats")):
        data["message_template"] = _apply_end_stream_stats_to_template(
            context, lang, str(data.get("message_template") or "")
        )
    elif alert_type == "end":
        from end_stream_stats import strip_end_stream_stats

        data["message_template"] = strip_end_stream_stats(
            str(data.get("message_template") or ""),
            str(data.get("stream_platform") or "twitch"),
        )
    notify_on_category_change = (
        bool(data.get("notify_on_category_change", False)) or alert_type == "category"
    )
    # Legacy column; delivery always deletes same-streamer priors when delete_previous.
    delete_other_alerts = False
    if alert_type == "live":
        notify_on_live = True
        notify_on_end = False
        notify_on_category_change = False
        notify_on_drops = False
    elif alert_type == "end":
        notify_on_live = False
        notify_on_end = True
        notify_on_category_change = False
        notify_on_drops = False
    elif alert_type == "category":
        notify_on_live = False
        notify_on_end = False
        notify_on_category_change = True
        notify_on_drops = False
    elif alert_type == "upcoming":
        notify_on_live = False
        notify_on_end = False
        notify_on_category_change = False
        notify_on_drops = False
    elif alert_type == "drops":
        notify_on_live = False
        notify_on_end = False
        notify_on_category_change = False
        notify_on_drops = True
    else:
        notify_on_live = bool(data.get("notify_on_live", True))
        notify_on_drops = bool(data.get("notify_on_drops", False))

    drops_game_id = str(data.get("drops_game_id") or "") if notify_on_drops else ""

    try:
        if edit_sub_id and live_addon:
            ok = db.update_subscription(
                edit_sub_id,
                owner_id,
                message_template=data["message_template"],
                dest_type=dest_type,
                chat_id=chat_id,
                thread_id=thread_id,
                delete_previous=delete_previous,
                notify_delete_fail=notify_delete_fail,
                pin_message=pin_message,
                disable_link_preview=bool(data.get("disable_link_preview", False))
                or bool(data.get("image_file_id")),
                disable_notification=disable_notification,
                manual_template=bool(data.get("manual_template")),
                end_stream_stats=(
                    bool(data.get("end_stream_stats")) if alert_type == "end" else False
                ),
                end_edit_live_alert=(
                    bool(data.get("end_edit_live_alert"))
                    if alert_type == "end"
                    else False
                ),
                strip_name_mentions=bool(data.get("strip_name_mentions")),
                attach_chat_button=False,
                attach_live_remind_button=False,
                notify_on_schedule_cancel=False,
                schedule_cancel_template="",
                custom_buttons=str(data.get("custom_buttons") or "[]"),
                multistream_channels=str(data.get("multistream_channels") or "[]"),
                button_style=str(data.get("button_style") or ""),
                delay_minutes=int(data.get("delay_minutes", 0)),
                suppress_repeat_minutes=prem.suppress_repeat_minutes_for_create(
                    twitch_username=str(data.get("twitch_username") or ""),
                    is_demo=demo_mode.is_active(owner_id),
                    requested=int(data.get("suppress_repeat_minutes", 0)),
                ),
                repeat_notify_minutes=repeat_notify_minutes,
                block_overlap=block_overlap,
                block_repeat_when_last=block_repeat_when_last,
                ignore_keywords=str(data.get("ignore_keywords", "")),
                use_global_ignore=bool(data.get("use_global_ignore")),
                category_filter=str(data.get("category_filter") or ""),
                image_file_id=data.get("image_file_id") or None,
                image_position=str(data.get("image_position") or ""),
                notify_on_live=True,
                notify_on_collab=(
                    bool(data.get("notify_on_collab"))
                    and bool(str(data.get("collab_message_template") or "").strip())
                ),
                collab_message_template=(
                    str(data.get("collab_message_template") or "")
                    if bool(data.get("notify_on_collab"))
                    else ""
                ),
                collab_edit_previous=(
                    bool(data.get("collab_edit_previous"))
                    if bool(data.get("notify_on_collab"))
                    and bool(str(data.get("collab_message_template") or "").strip())
                    else False
                ),
                discord_webhook=discord_webhook,
                webhook_url=outbound_webhook_url,
                webhook_secret=outbound_webhook_secret,
            )
            if not ok:
                await context.bot.send_message(
                    reply_chat_id(update),
                    t("sub_not_found", lang),
                    reply_markup=_menu(lang, owner_id),
                )
                context.user_data.clear()
                return ConversationHandler.END
            sub_id = edit_sub_id
        elif edit_sub_id:
            ok = db.update_subscription(
                edit_sub_id,
                owner_id,
                dest_type=dest_type,
                chat_id=chat_id,
                thread_id=thread_id,
                delete_previous=delete_previous,
                notify_delete_fail=notify_delete_fail,
                delete_other_alerts=delete_other_alerts,
                pin_message=pin_message,
                disable_notification=disable_notification,
                manual_template=bool(data.get("manual_template")),
                end_stream_stats=(
                    bool(data.get("end_stream_stats")) if alert_type == "end" else False
                ),
                end_edit_live_alert=(
                    bool(data.get("end_edit_live_alert"))
                    if alert_type == "end"
                    else False
                ),
                discord_webhook=discord_webhook,
                webhook_url=outbound_webhook_url,
                webhook_secret=outbound_webhook_secret,
            )
            if not ok:
                await context.bot.send_message(
                    reply_chat_id(update),
                    t("sub_not_found", lang),
                    reply_markup=_menu(lang, owner_id),
                )
                context.user_data.clear()
                return ConversationHandler.END
            sub_id = edit_sub_id
        else:
            from config import MAX_SUBSCRIPTIONS_PER_OWNER

            if len(_subs_for_owner(db, owner_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
                await context.bot.send_message(
                    reply_chat_id(update),
                    t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER),
                    reply_markup=_menu(lang, owner_id),
                )
                context.user_data.clear()
                return ConversationHandler.END
            create_enabled = True
            if create_enabled and not await prem.can_enable_more_async(
                context.bot,
                db,
                owner_id,
                twitch_username=str(data.get("twitch_username") or ""),
            ):
                create_enabled = False
            provisional = SimpleNamespace(
                notify_on_live=notify_on_live,
                notify_on_end=notify_on_end,
                notify_on_category_change=notify_on_category_change,
                notify_on_drops=notify_on_drops,
                schedule_reminder_configured=bool(
                    data.get("schedule_reminder_configured")
                )
                or int(data.get("schedule_reminder_minutes", 0)) > 0,
                twitch_username=str(data.get("twitch_username") or ""),
            )
            if create_enabled and not await prem.alert_type_entitled(
                context.bot, db, owner_id, provisional
            ):
                create_enabled = False
            sub_id = db.add_subscription(
                owner_id=owner_id,
                twitch_username=data["twitch_username"],
                twitch_user_id=data["twitch_user_id"],
                message_template=data["message_template"],
                dest_type=dest_type,
                chat_id=chat_id,
                thread_id=thread_id,
                delete_previous=delete_previous,
                notify_delete_fail=notify_delete_fail,
                pin_message=pin_message,
                delete_previous_after_minutes=int(
                    data.get("delete_previous_after_minutes")
                    if data.get("delete_previous_after_minutes") is not None
                    else 2820
                ),
                pin_unpin_after_minutes=int(
                    data.get("pin_unpin_after_minutes")
                    if data.get("pin_unpin_after_minutes") is not None
                    else -1
                ),
                disable_link_preview=bool(data.get("disable_link_preview", False))
                or bool(data.get("image_file_id")),
                disable_notification=disable_notification,
                manual_template=bool(data.get("manual_template")),
                end_stream_stats=(
                    bool(data.get("end_stream_stats")) if alert_type == "end" else False
                ),
                end_edit_live_alert=(
                    bool(data.get("end_edit_live_alert"))
                    if alert_type == "end"
                    else False
                ),
                strip_name_mentions=bool(data.get("strip_name_mentions")),
                attach_chat_button=False,
                attach_live_remind_button=(
                    bool(data.get("attach_live_remind_button"))
                    if alert_type == "upcoming"
                    else False
                ),
                notify_on_schedule_cancel=(
                    bool(data.get("notify_on_schedule_cancel"))
                    and bool(str(data.get("schedule_cancel_template") or "").strip())
                    if alert_type == "upcoming"
                    else False
                ),
                schedule_cancel_template=(
                    str(data.get("schedule_cancel_template") or "")
                    if alert_type == "upcoming"
                    and bool(data.get("notify_on_schedule_cancel"))
                    else ""
                ),
                top_donations=(
                    bool(data.get("top_donations")) if alert_type == "end" else False
                ),
                top_donations_template=(
                    str(data.get("top_donations_template") or "")
                    if alert_type == "end" and data.get("top_donations")
                    else ""
                ),
                custom_buttons=str(data.get("custom_buttons") or "[]"),
                multistream_channels=(
                    str(data.get("multistream_channels") or "[]")
                    if notify_on_live
                    else "[]"
                ),
                button_style=str(data.get("button_style") or ""),
                delay_minutes=int(data.get("delay_minutes", 0)),
                suppress_repeat_minutes=(
                    0
                    if notify_on_category_change
                    else prem.suppress_repeat_minutes_for_create(
                        twitch_username=str(data.get("twitch_username") or ""),
                        is_demo=demo_mode.is_active(owner_id),
                        requested=int(data.get("suppress_repeat_minutes", 0)),
                    )
                ),
                repeat_notify_minutes=(
                    repeat_notify_minutes if notify_on_live else ""
                ),
                block_overlap=block_overlap if notify_on_live else False,
                block_repeat_when_last=(
                    block_repeat_when_last if notify_on_live else False
                ),
                schedule_reminder_minutes=int(
                    data.get("schedule_reminder_minutes", 0)
                ),
                schedule_reminder_configured=bool(
                    data.get("schedule_reminder_configured")
                )
                or int(data.get("schedule_reminder_minutes", 0)) > 0,
                schedule_reminder_block_repeats=(
                    bool(data.get("schedule_reminder_block_repeats"))
                    or bool(data.get("adv_want_schedule_block_repeats"))
                    if alert_type == "upcoming"
                    else False
                ),
                ignore_keywords=str(data.get("ignore_keywords", "")),
                use_global_ignore=bool(data.get("use_global_ignore")),
                category_filter=str(data.get("category_filter") or ""),
                image_file_id=data.get("image_file_id") or None,
                image_position=str(data.get("image_position") or ""),
                enabled=create_enabled,
                notify_on_live=notify_on_live,
                notify_on_end=notify_on_end,
                notify_on_category_change=notify_on_category_change,
                notify_on_collab=(
                    bool(data.get("notify_on_collab"))
                    and bool(str(data.get("collab_message_template") or "").strip())
                    if notify_on_live
                    else False
                ),
                collab_message_template=(
                    str(data.get("collab_message_template") or "")
                    if notify_on_live and bool(data.get("notify_on_collab"))
                    else ""
                ),
                collab_edit_previous=(
                    bool(data.get("collab_edit_previous"))
                    if notify_on_live
                    and bool(data.get("notify_on_collab"))
                    and bool(str(data.get("collab_message_template") or "").strip())
                    else False
                ),
                notify_on_drops=notify_on_drops,
                drops_game_id=drops_game_id,
                delete_other_alerts=delete_other_alerts,
                is_demo=demo_mode.is_active(owner_id),
                use_stream_defaults=bool(data.get("use_stream_defaults")),
                discord_webhook=discord_webhook,
                webhook_url=outbound_webhook_url,
                webhook_secret=outbound_webhook_secret,
                stream_platform=str(data.get("stream_platform") or "twitch"),
                stream_url=str(data.get("stream_url") or ""),
            )
            if (
                notify_on_live
                and bool(data.get("notify_on_collab"))
                and bool(str(data.get("collab_message_template") or "").strip())
            ):
                from handlers.collab import ensure_collab_for_subscription

                created = db.get_subscription_by_id(sub_id)
                if created is not None:
                    err_key = ensure_collab_for_subscription(
                        db, context.application.bot_data["twitch"], created
                    )
                    if err_key == "collab_login_mismatch":
                        db.update_subscription(
                            sub_id,
                            owner_id,
                            notify_on_collab=False,
                            collab_message_template="",
                            collab_edit_previous=False,
                        )
                        await context.bot.send_message(
                            reply_chat_id(update),
                            t("collab_login_mismatch", lang),
                        )
                    elif err_key and err_key != "collab_needs_oauth":
                        await context.bot.send_message(
                            reply_chat_id(update),
                            t(err_key, lang),
                        )
            if not create_enabled:
                context.user_data["premium_created_disabled"] = True
    except Exception:
        logger.exception("Failed to save subscription for owner %s", owner_id)
        await context.bot.send_message(
            reply_chat_id(update),
            t("save_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        context.user_data.clear()
        return ConversationHandler.END

    request_context.annotate(
        subscription_id=int(sub_id),
        subscription_action="update" if wizard_edit else "create",
        alert_type=alert_type or "live",
        twitch_username=str(data.get("twitch_username") or ""),
        dest_type=dest_type,
    )

    if (
        edit_sub_id
        and not live_addon
        and (
            not wizard_edit
            or (dest_type == "discord" and discord_webhook)
            or (dest_type == "webhook" and outbound_webhook_url)
            or (dest_type == "max" and int(chat_id or 0) != 0)
            or (dest_type == "vk" and int(chat_id or 0) != 0)
        )
    ):
        # Enable leftover paused create rows on final save; also re-enable external dests on edit.
        can = await prem.may_enable_subscription_async(
            context.bot,
            db,
            owner_id,
            twitch_username=str(data.get("twitch_username") or ""),
        )
        provisional = SimpleNamespace(
            notify_on_live=notify_on_live,
            notify_on_end=notify_on_end,
            notify_on_category_change=notify_on_category_change,
            notify_on_drops=notify_on_drops,
            schedule_reminder_configured=bool(
                data.get("schedule_reminder_configured")
            )
            or int(data.get("schedule_reminder_minutes", 0)) > 0,
            twitch_username=str(data.get("twitch_username") or ""),
        )
        if can and not await prem.alert_type_entitled(
            context.bot, db, owner_id, provisional
        ):
            can = False
        db.clear_delivery_paused(int(edit_sub_id), enabled=can)
        if can:
            # Enabling through any path finishes the create-wizard draft.
            db.update_subscription(
                int(edit_sub_id), owner_id, wizard_draft=False
            )
        if not can and not wizard_edit:
            context.user_data["premium_created_disabled"] = True

    if dest_type == "discord" and discord_webhook and sub_id:
        saved = db.get_subscription(int(sub_id), owner_id)
        if saved is not None:
            try:
                await _post_discord_setup_sample(
                    bot=context.bot,
                    db=db,
                    sub=saved,
                    lang=lang,
                    twitch=context.application.bot_data.get("twitch"),
                )
            except Exception:
                logger.warning(
                    "Discord setup sample failed for owner=%s sub=%s",
                    owner_id,
                    sub_id,
                    exc_info=True,
                )

    if dest_type == "webhook" and outbound_webhook_url and sub_id:
        saved = db.get_subscription(int(sub_id), owner_id)
        if saved is not None:
            try:
                await _post_outbound_webhook_setup_sample(
                    bot=context.bot,
                    db=db,
                    sub=saved,
                    lang=lang,
                )
            except Exception:
                logger.warning(
                    "Webhook setup sample failed for owner=%s sub=%s",
                    owner_id,
                    sub_id,
                    exc_info=True,
                )

    if (
        int(data.get("schedule_reminder_minutes", 0)) > 0
        or notify_on_drops
    ):
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)

    analytics.capture(
        owner_id,
        "subscription_updated" if wizard_edit else "subscription_created",
        {
            "dest_type": dest_type,
            "notify_on_live": notify_on_live,
            "notify_on_end": notify_on_end,
            "notify_on_category_change": notify_on_category_change,
            "has_schedule_reminder": int(data.get("schedule_reminder_minutes", 0)) > 0,
            "is_demo": demo_mode.is_active(owner_id),
            "live_addon": bool(live_addon),
        },
        send_feature_flags=not wizard_edit,
    )

    schedule_only_pending = (
        not wizard_edit
        and not live_addon
        and not notify_on_live
        and not notify_on_end
        and not notify_on_category_change
        and int(data.get("schedule_reminder_minutes", 0)) > 0
    )

    async def _prepare_telegram_channels_note() -> str:
        if wizard_edit:
            return ""
        from streamer_telegram import prepare_streamer_telegram_for_setup

        twitch_client = context.application.bot_data.get("twitch")
        return await prepare_streamer_telegram_for_setup(
            bot=context.bot,
            db=db,
            twitch=twitch_client,
            lang=lang,
            twitch_login=str(data.get("twitch_username") or ""),
            dest_type=str(dest_type or ""),
            chat_id=int(chat_id),
            alert_type=str(data.get("alert_type") or ""),
        )

    if schedule_only_pending and alert_type != "upcoming":
        if update.callback_query:
            try:
                await update.callback_query.edit_message_text(
                    t(
                        "sub_created_short",
                        lang,
                        sub_id=_owner_sub_number(db, owner_id, sub_id),
                    )
                )
            except BadRequest:
                pass
        await _prepare_telegram_channels_note()
        context.user_data.clear()
        context.user_data["pending_live_sub_id"] = sub_id
        await context.bot.send_message(
            reply_chat_id(update),
            t("schedule_live_add_prompt", lang),
            reply_markup=schedule_live_add_keyboard(lang),
        )
        return _wz()["SCHEDULE_LIVE_ASK"]

    created_disabled = bool(context.user_data.pop("premium_created_disabled", False))
    ai_sub_flow = bool(data.get("ai_sub_flow"))
    context.user_data.clear()
    telegram_channels_note = ""
    user_sub_num = _owner_sub_number(db, owner_id, sub_id)

    if wizard_edit:
        # One confirmation with the owner-facing #; callback message → ✓ below.
        text = t("edit_updated", lang, sub_id=user_sub_num)
    elif schedule_only_pending:
        thread_note = (
            t("thread_note", lang, thread_id=thread_id) if thread_id else ""
        )
        remind = int(data.get("schedule_reminder_minutes", 0))
        text = t(
            "setup_schedule_only_done",
            lang,
            sub_id=user_sub_num,
            platform=_platform_label(data.get("stream_platform"), lang),
            twitch_username=data["twitch_username"],
            schedule_reminder_note=t(
                "schedule_reminder_yes_note", lang, minutes=remind
            ),
            dest=dest_label(dest_type, lang),
            thread_note=thread_note,
        )
    else:
        thread_note = (
            t("thread_note", lang, thread_id=thread_id) if thread_id else ""
        )
        delete_note = (
            t("delete_yes", lang)
            if delete_previous
            else t("delete_no", lang)
        )
        pin_note = t("pin_yes", lang) if pin_message else t("pin_no", lang)
        has_image = bool(data.get("image_file_id"))
        preview_disabled = bool(data.get("disable_link_preview", False)) or has_image
        preview_note = (
            t("preview_off", lang) if preview_disabled else t("preview_on", lang)
        )
        if has_image:
            if is_stream_video_preview_image(data.get("image_file_id")):
                image_note = t("image_stream_video_preview_note", lang)
            elif is_stream_file_video_preview_image(data.get("image_file_id")):
                image_note = t("image_stream_file_video_preview_note", lang)
            elif is_stream_preview_image(data.get("image_file_id")):
                image_note = t("image_stream_preview_note", lang)
            elif is_game_cover_image(data.get("image_file_id")):
                image_note = t("image_game_cover_note", lang)
            elif is_ai_game_cover_image(data.get("image_file_id")):
                image_note = t("image_ai_cover_note", lang)
            else:
                pos = str(data.get("image_position") or "")
                image_note = (
                    t("image_after_note", lang)
                    if pos == "after"
                    else t("image_before_note", lang)
                )
        else:
            image_note = t("image_no_note", lang)
        ignore_keywords = str(data.get("ignore_keywords", ""))
        use_global_ignore = bool(data.get("use_global_ignore"))
        ignore_keywords_note = _ignore_keywords_note(
            ignore_keywords, use_global_ignore, lang
        )
        delay_minutes = int(data.get("delay_minutes", 0))
        delay_note = (
            t("delay_yes_note", lang, minutes=delay_minutes)
            if delay_minutes > 0
            else t("delay_no_note", lang)
        )
        suppress = int(data.get("suppress_repeat_minutes", 0))
        if notify_on_category_change:
            repeat_note = ""
        else:
            repeat_note = (
                t("repeat_no_note", lang, minutes=suppress)
                if suppress > 0
                else t("repeat_yes_note", lang)
            )
        remind = int(data.get("schedule_reminder_minutes", 0))
        schedule_reminder_note = (
            t("schedule_reminder_yes_note", lang, minutes=remind)
            if remind > 0
            else t("schedule_reminder_no_note", lang)
        )
        if notify_on_category_change:
            alert_note = t(
                "alert_note_category",
                lang,
                twitch_username=data["twitch_username"],
            )
        else:
            alert_note = t(
                "alert_note_end" if notify_on_end else "alert_note_live",
                lang,
                twitch_username=data["twitch_username"],
            )
        telegram_channels_note = await _prepare_telegram_channels_note()
        text = t(
            "setup_done",
            lang,
            sub_id=user_sub_num,
            platform=_platform_label(data.get("stream_platform"), lang),
            twitch_username=data["twitch_username"],
            dest=dest_label(dest_type, lang),
            thread_note=thread_note,
            delete_note=delete_note,
            delete_fail_note="",
            pin_note=pin_note,
            preview_note=preview_note,
            image_note=image_note,
            ignore_keywords_note=ignore_keywords_note,
            delay_note=delay_note,
            repeat_note=repeat_note,
            schedule_reminder_note=schedule_reminder_note,
            alert_note=alert_note,
            telegram_channels_note=telegram_channels_note,
            alert_settings_note=setup_alert_settings_note(
                data.get("stream_platform"), lang
            ),
        )

    if update.callback_query:
        try:
            # Avoid duplicating edit_updated / setup summary on the wizard card.
            await retire_setup_card(context.bot, update.callback_query, context)
        except BadRequest:
            pass

    menu_kb = _menu(lang, owner_id)
    setup_kwargs: dict = {}
    if telegram_channels_note or "<b>" in text:
        setup_kwargs["parse_mode"] = ParseMode.HTML
        setup_kwargs["disable_web_page_preview"] = True
    from handlers.delivery import is_stream_setup_test_kind

    # Test button only for stream alerts (live / end / category / upcoming).
    show_setup_test = bool(sub_id) and is_stream_setup_test_kind(alert_type or "live")
    if wizard_edit and sub_id:
        setup_kwargs["reply_markup"] = edit_updated_keyboard(
            int(sub_id), lang, show_test=show_setup_test
        )
    elif show_setup_test:
        setup_kwargs["reply_markup"] = setup_done_keyboard(int(sub_id), lang)
    else:
        setup_kwargs["reply_markup"] = menu_kb
    await context.bot.send_message(reply_chat_id(update), text, **setup_kwargs)
    if dest_type == "webhook" and webhook_secret_plain:
        await context.bot.send_message(
            reply_chat_id(update),
            t("webhook_secret_note", lang, secret=html.escape(webhook_secret_plain)),
            parse_mode=ParseMode.HTML,
            reply_markup=menu_kb,
            disable_web_page_preview=True,
        )
    if created_disabled:
        await context.bot.send_message(
            reply_chat_id(update),
            t("premium_created_disabled", lang, limit=prem.free_active_limit()),
            reply_markup=menu_kb,
        )
    if ai_sub_flow and not wizard_edit:
        await context.bot.send_message(
            reply_chat_id(update),
            t("ai_sub_advanced_tip", lang),
            reply_markup=menu_kb,
        )
    return ConversationHandler.END


async def deliver_test_alert(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    sub,
    *,
    lang: str,
) -> None:
    """Deliver a test alert to the saved destination (setup_done + edit menu).

    Callers check that the alert is a stream alert and the destination is ready.
    """
    query = update.callback_query
    owner_id = int(update.effective_user.id)
    from handlers.delivery import (
        _send_notification,
        _send_test,
        resolve_setup_test_stream,
        setup_test_alert_type,
    )

    await query.answer(t("setup_test_sending", lang))
    if bool(getattr(sub, "manual_template", False)):
        # «Ручной шаблон»: ask for the text in DM, deliver on the reply.
        from handlers.manual_alerts import request_manual_alert_text

        await request_manual_alert_text(
            context.bot,
            db,
            sub,
            setup_test_alert_type(sub),
            is_test=True,
            force=True,
        )
        return
    twitch: TwitchClient | None = context.application.bot_data.get("twitch")

    stream = None
    if twitch is not None:
        stream = await resolve_setup_test_stream(twitch, sub)

    ok = False
    if stream is None:
        stub = t(
            "setup_test_no_stream",
            lang,
            twitch_username=sub.twitch_username,
        )
        if sub.dest_type in ("discord", "webhook", "max", "vk"):
            ok = await _send_notification(
                context.bot,
                db,
                sub,
                stub,
                alert_type="live",
                stream=None,
                twitch=twitch,
                bot_data=context.application.bot_data,
                test_send=True,
            )
        else:
            from dm_topics import resolve_alert_thread_id

            thread_id = await resolve_alert_thread_id(
                context.bot, db, sub, setup_test_alert_type(sub)
            )
            err = await _send_test(
                context.bot, sub.chat_id, thread_id, stub, db=db
            )
            ok = err is None
    else:
        username = str(
            stream.get("user_login")
            or stream.get("user_name")
            or sub.twitch_username
            or ""
        )
        game = str(stream.get("game_name") or "")
        title = str(stream.get("title") or "")
        text = _render_sub_template(
            sub,
            username,
            game,
            title,
            twitch=twitch,
            stream=stream,
            lang=lang,
        )
        ok = await _send_notification(
            context.bot,
            db,
            sub,
            text,
            alert_type=setup_test_alert_type(sub),
            stream=stream,
            stream_id=str(stream.get("id") or ""),
            twitch=twitch,
            bot_data=context.application.bot_data,
            test_send=True,
        )

    analytics.capture(
        owner_id,
        "setup_test_alert",
        {
            "subscription_id": sub.id,
            "dest_type": sub.dest_type,
            "had_stream": stream is not None,
            "ok": bool(ok),
        },
    )
    await context.bot.send_message(
        reply_chat_id(update),
        t("setup_test_sent" if ok else "setup_test_failed", lang),
        reply_markup=_menu(lang, owner_id),
    )


async def on_setup_test_alert(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Inline «Send test alert» on setup_done — deliver to the saved destination."""
    query = update.callback_query
    if query is None or not query.data:
        return
    if not is_private_chat(update):
        await query.answer()
        return
    try:
        sub_id = int(str(query.data).split(":", 1)[1])
    except (IndexError, ValueError, TypeError):
        await query.answer()
        return

    owner_id = int(update.effective_user.id)
    lang = _user_lang(context, owner_id)
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, owner_id)
    from handlers.delivery import subscription_allows_setup_test

    if (
        sub is None
        or not sub.destination_ready()
        or not subscription_allows_setup_test(sub)
    ):
        await query.answer(t("setup_test_failed", lang), show_alert=True)
        return
    await deliver_test_alert(update, context, db, sub, lang=lang)

