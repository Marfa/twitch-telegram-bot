"""Free-text AI wizard for classic stream-alert subscriptions (Groq)."""
from __future__ import annotations

import asyncio
import logging
from html import escape as html_escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

import analytics
import premium as prem
from ai_clips import groq_api_ready
from ai_subscription_intent import (
    IntentNeedLogin,
    IntentReject,
    SubscriptionIntent,
    extract_subscription_intent,
    intent_from_dict,
    intent_to_dict,
    looks_like_cover_request,
    merge_login_intent,
    need_login_from_dict,
    need_login_to_dict,
    try_bare_channel_intent,
)
from bot_helpers import _user_lang, _wizard, reply_chat_id, retire_setup_card
from db import Database
from i18n import btn, dest_label, t
from twitch import TwitchClient

logger = logging.getLogger(__name__)


def _log_ai_sub_prompt(
    db: Database,
    user_id: int,
    *,
    prompt_text: str,
    outcome: str,
    source: str,
    reject_reason: str | None = None,
    alert_type: str = "",
    twitch_login: str = "",
    dest: str = "",
) -> None:
    try:
        db.add_ai_subscription_log(
            user_id,
            prompt_text=prompt_text,
            outcome=outcome,
            reject_reason=reject_reason,
            alert_type=alert_type,
            twitch_login=twitch_login,
            dest=dest,
            source=source,
        )
    except Exception:
        logger.exception("ai_subscription_log write failed for user %s", user_id)

_ALERT_TYPE_I18N = {
    "live": "alert_type_live",
    "end": "alert_type_end",
    "category": "alert_type_category",
    "upcoming": "alert_type_upcoming",
}


def _alert_type_label(kind: str, lang: str) -> str:
    return t(_ALERT_TYPE_I18N.get(kind, "alert_type_live"), lang)


def _ai_states() -> dict[str, int]:
    from bot import AI_SUB_CONFIRM, AI_SUB_PROMPT

    return {"AI_SUB_PROMPT": AI_SUB_PROMPT, "AI_SUB_CONFIRM": AI_SUB_CONFIRM}


def ai_sub_confirm_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("ai_sub_confirm_btn", lang),
                    callback_data="ai_sub:confirm",
                )
            ],
            [
                InlineKeyboardButton(
                    t("ai_sub_retry_btn", lang),
                    callback_data="ai_sub:retry",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang),
                    callback_data="ai_sub:cancel",
                )
            ],
        ]
    )


def ai_sub_prompt_keyboard(lang: str) -> InlineKeyboardMarkup:
    from i18n import wizard_nav_inline

    return wizard_nav_inline(lang, back=True)


async def start_ai_subscription(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Entry from alert_type:ai under «Начало стрима»."""
    from handlers.wizard import _set_wizard_back, cancel

    query = update.callback_query
    if query:
        await query.answer()
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    states = _ai_states()

    if not groq_api_ready():
        text = t("ai_sub_unavailable", lang)
        if query:
            try:
                await query.edit_message_text(text)
            except BadRequest:
                await context.bot.send_message(reply_chat_id(update), text)
        else:
            await update.effective_message.reply_text(text)
        return await cancel(update, context)

    # Keep alert-type screen session; clear prior AI draft only.
    for key in (
        "ai_sub_intent",
        "ai_sub_twitch_user_id",
        "ai_sub_twitch_display_name",
        "ai_sub_advanced_note",
        "ai_sub_editing_description",
        "ai_sub_pending",
        "ai_sub_cover_hint",
    ):
        context.user_data.pop(key, None)

    prompt = t("ai_sub_prompt", lang)
    markup = ai_sub_prompt_keyboard(lang)
    if query:
        try:
            await query.edit_message_text(prompt, reply_markup=markup)
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update), prompt, reply_markup=markup
            )
    else:
        await update.effective_message.reply_text(prompt, reply_markup=markup)

    _set_wizard_back(context, states["AI_SUB_PROMPT"])
    analytics.capture(user_id, "ai_sub_started", {})
    return states["AI_SUB_PROMPT"]


async def receive_ai_subscription_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.wizard import _set_wizard_back

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    states = _ai_states()
    text = (update.effective_message.text or "").strip()
    if not text:
        await update.effective_message.reply_text(
            t("ai_sub_prompt", lang),
            reply_markup=ai_sub_prompt_keyboard(lang),
        )
        return states["AI_SUB_PROMPT"]

    db: Database = context.application.bot_data["db"]
    pending = need_login_from_dict(context.user_data.get("ai_sub_pending"))
    cover_requested = bool(
        (pending.cover_requested if pending else False)
        or looks_like_cover_request(text)
        or (pending and looks_like_cover_request(pending.prompt_text))
    )
    # Prefer bare login/URL without Groq; else structured extract.
    if pending is not None:
        combined = (
            f"{pending.prompt_text}\nFollow-up channel or details: {text}"
        ).strip()
        result: SubscriptionIntent | IntentNeedLogin | IntentReject = (
            await asyncio.to_thread(
                lambda: extract_subscription_intent(combined, allow_bare=False)
            )
        )
        source = "groq"
        bare_follow = try_bare_channel_intent(text)
        if isinstance(result, IntentReject) and result.reason == "unavailable":
            if bare_follow is not None:
                result = merge_login_intent(bare_follow, pending)
                source = "bare"
        elif isinstance(result, IntentNeedLogin) and bare_follow is not None:
            result = merge_login_intent(bare_follow, pending)
            source = "bare"
        elif isinstance(result, SubscriptionIntent) and (
            pending.message_template or pending.cover_requested
        ):
            result = merge_login_intent(result, pending)
    else:
        bare = try_bare_channel_intent(text)
        if bare is not None:
            result = bare
            source = "bare"
        else:
            result = await asyncio.to_thread(extract_subscription_intent, text)
            source = "groq"

    # Never relay model chatter — only structured intent → our canned copy.
    if isinstance(result, IntentNeedLogin):
        draft = result
        if not draft.prompt_text:
            draft = IntentNeedLogin(
                alert_type=draft.alert_type,
                dest=draft.dest,
                message_template=draft.message_template,
                advanced_requested=list(draft.advanced_requested),
                platform=draft.platform,
                stream_url=draft.stream_url,
                cover_requested=draft.cover_requested or cover_requested,
                prompt_text=text if pending is None else pending.prompt_text,
            )
        elif pending is not None:
            draft = IntentNeedLogin(
                alert_type=draft.alert_type or pending.alert_type,
                dest=draft.dest or pending.dest,
                message_template=draft.message_template or pending.message_template,
                advanced_requested=list(
                    draft.advanced_requested or pending.advanced_requested
                ),
                platform=draft.platform or pending.platform,
                stream_url=draft.stream_url or pending.stream_url,
                cover_requested=draft.cover_requested
                or pending.cover_requested
                or cover_requested,
                prompt_text=pending.prompt_text or draft.prompt_text,
            )
        context.user_data["ai_sub_pending"] = need_login_to_dict(draft)
        _log_ai_sub_prompt(
            db,
            user_id,
            prompt_text=text,
            outcome="rejected",
            source=source,
            reject_reason="need_login",
            alert_type=draft.alert_type,
            dest=draft.dest,
        )
        reply = t("ai_sub_need_login", lang)
        if draft.cover_requested or cover_requested:
            reply = f"{reply}\n\n{t('ai_sub_cover_upload_hint', lang)}"
            context.user_data["ai_sub_cover_hint"] = True
        await update.effective_message.reply_text(
            reply,
            reply_markup=ai_sub_prompt_keyboard(lang),
        )
        analytics.capture(user_id, "ai_sub_rejected", {"reason": "need_login"})
        return states["AI_SUB_PROMPT"]

    if isinstance(result, IntentReject):
        key = {
            "not_subscription": "ai_sub_not_subscription",
            "unclear": "ai_sub_unclear",
            "unsupported": "ai_sub_unsupported",
            "unavailable": "ai_sub_unavailable",
            "parse_error": "ai_sub_unclear",
            "ai_clips": "ai_sub_ai_clips",
        }.get(result.reason, "ai_sub_not_subscription")
        _log_ai_sub_prompt(
            db,
            user_id,
            prompt_text=text,
            outcome="rejected",
            source=source,
            reject_reason=result.reason,
        )
        await update.effective_message.reply_text(
            t(key, lang),
            reply_markup=ai_sub_prompt_keyboard(lang),
        )
        analytics.capture(
            user_id, "ai_sub_rejected", {"reason": result.reason}
        )
        return states["AI_SUB_PROMPT"]

    intent: SubscriptionIntent = result
    context.user_data.pop("ai_sub_pending", None)
    twitch: TwitchClient = context.application.bot_data["twitch"]
    platform = (intent.platform or "twitch").strip().lower()

    if platform not in ("", "twitch"):
        # Non-Twitch platforms: no Helix lookup, synthetic subscription id.
        import stream_platforms as sp

        ext = (
            sp.parse_external_stream_url(intent.stream_url)
            if intent.stream_url
            else None
        )
        if ext is None:
            ext = sp.channel_from_subscription(
                stream_platform=platform,
                twitch_username=intent.twitch_login,
                twitch_user_id="",
                stream_url=intent.stream_url,
            )
        if ext is None:
            _log_ai_sub_prompt(
                db,
                user_id,
                prompt_text=text,
                outcome="rejected",
                source=source,
                reject_reason="external_not_parsed",
            )
            await update.effective_message.reply_text(
                t("channel_external_not_parsed", lang),
                reply_markup=ai_sub_prompt_keyboard(lang),
            )
            analytics.capture(
                user_id, "ai_sub_rejected", {"reason": "external_not_parsed"}
            )
            return states["AI_SUB_PROMPT"]
        platform = ext.platform
        helix_login = str(ext.channel_id or "").strip()
        display = str(ext.label or helix_login).strip() or helix_login
        twitch_user_id = sp.external_user_id(platform, helix_login)
        stream_url = str(ext.url or "").strip()
        display = f"{display} ({t(f'platform_{platform}', lang)})"
    else:
        platform = "twitch"
        stream_url = ""
        login = twitch.parse_username(intent.twitch_login) or intent.twitch_login
        try:
            user = await asyncio.to_thread(twitch.get_user, login)
        except Exception:
            logger.exception("ai_sub helix lookup failed for %s", login)
            user = None
        if not user:
            _log_ai_sub_prompt(
                db,
                user_id,
                prompt_text=text,
                outcome="channel_not_found",
                source=source,
                alert_type=intent.alert_type,
                twitch_login=login,
                dest=intent.dest,
            )
            await update.effective_message.reply_text(
                t("ai_sub_channel_not_found", lang, login=html_escape(login)),
                parse_mode=ParseMode.HTML,
                reply_markup=ai_sub_prompt_keyboard(lang),
            )
            return states["AI_SUB_PROMPT"]

        helix_login = str(user.get("login") or login).lower()
        display = str(user.get("display_name") or helix_login)
        twitch_user_id = str(user.get("id") or "")

    if intent.alert_type != "live":
        entitled = await prem.has_feature(
            context.bot, db, user_id, "alert_types"
        )
        if not entitled and not prem.is_promo_channel(helix_login, db):
            _log_ai_sub_prompt(
                db,
                user_id,
                prompt_text=text,
                outcome="premium_alert_type",
                source=source,
                alert_type=intent.alert_type,
                twitch_login=helix_login,
                dest=intent.dest,
            )
            await update.effective_message.reply_text(
                t("ai_sub_premium_alert_type", lang),
                reply_markup=ai_sub_prompt_keyboard(lang),
            )
            analytics.capture(
                user_id,
                "ai_sub_premium_alert_type",
                {"alert_type": intent.alert_type},
            )
            return states["AI_SUB_PROMPT"]

    premium_adv = [k for k in intent.advanced_requested if k != "image"]
    if premium_adv:
        await update.effective_message.reply_text(
            t("ai_sub_advanced_premium_note", lang)
        )
    if cover_requested or "image" in intent.advanced_requested:
        context.user_data["ai_sub_cover_hint"] = True
        await update.effective_message.reply_text(
            t("ai_sub_cover_upload_hint", lang)
        )

    if intent.message_template:
        template = intent.message_template
    elif platform == "twitch":
        template = t("import_default_template", lang)
    else:
        template = t("ai_sub_external_template", lang)
    dest = intent.dest if intent.dest in ("dm", "group", "channel") else "dm"

    context.user_data["ai_sub_intent"] = intent_to_dict(
        SubscriptionIntent(
            alert_type=intent.alert_type,
            twitch_login=helix_login,
            dest=dest,
            message_template=template,
            advanced_requested=list(intent.advanced_requested),
            platform=platform,
            stream_url=stream_url,
        )
    )
    context.user_data["ai_sub_twitch_user_id"] = twitch_user_id
    context.user_data["ai_sub_twitch_display_name"] = display
    context.user_data["ai_sub_advanced_note"] = bool(intent.advanced_requested)

    type_label = _alert_type_label(intent.alert_type, lang)
    dest_lbl = dest_label(dest, lang)
    card = t(
        "ai_sub_confirm_card",
        lang,
        alert_type=type_label,
        channel=html_escape(display),
        login=html_escape(helix_login),
        dest=dest_lbl,
        template=html_escape(template),
    )
    await update.effective_message.reply_text(
        card,
        parse_mode=ParseMode.HTML,
        reply_markup=ai_sub_confirm_keyboard(lang),
        disable_web_page_preview=True,
    )
    context.user_data.pop("ai_sub_editing_description", None)
    _set_wizard_back(context, states["AI_SUB_CONFIRM"])
    _log_ai_sub_prompt(
        db,
        user_id,
        prompt_text=text,
        outcome="confirm_shown",
        source=source,
        alert_type=intent.alert_type,
        twitch_login=helix_login,
        dest=dest,
    )
    analytics.capture(
        user_id,
        "ai_sub_confirm_shown",
        {
            "alert_type": intent.alert_type,
            "dest": dest,
            "advanced": bool(intent.advanced_requested),
        },
    )
    return states["AI_SUB_CONFIRM"]


async def receive_ai_subscription_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.wizard import (
        _finish_subscription,
        _prompt_dest_step,
        _set_wizard_back,
        cancel,
    )

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    states = _ai_states()
    action = (query.data or "").split(":", 1)[-1]

    if action == "cancel":
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return await cancel(update, context)

    if action == "retry":
        # Keep draft so Back from the prompt restores this confirm card.
        context.user_data["ai_sub_editing_description"] = True
        try:
            await query.edit_message_text(
                t("ai_sub_prompt", lang),
                reply_markup=ai_sub_prompt_keyboard(lang),
            )
        except BadRequest:
            await context.bot.send_message(
                reply_chat_id(update),
                t("ai_sub_prompt", lang),
                reply_markup=ai_sub_prompt_keyboard(lang),
            )
        _set_wizard_back(context, states["AI_SUB_PROMPT"])
        return states["AI_SUB_PROMPT"]

    if action != "confirm":
        return states["AI_SUB_CONFIRM"]

    intent = intent_from_dict(context.user_data.get("ai_sub_intent"))
    twitch_user_id = str(context.user_data.get("ai_sub_twitch_user_id") or "")
    display = str(context.user_data.get("ai_sub_twitch_display_name") or "")
    if intent is None or not twitch_user_id:
        try:
            await query.edit_message_text(t("ai_sub_unclear", lang))
        except BadRequest:
            pass
        await context.bot.send_message(
            reply_chat_id(update),
            t("ai_sub_prompt", lang),
            reply_markup=ai_sub_prompt_keyboard(lang),
        )
        _set_wizard_back(context, states["AI_SUB_PROMPT"])
        return states["AI_SUB_PROMPT"]

    _apply_intent_to_wizard_user_data(
        context,
        intent=intent,
        twitch_user_id=twitch_user_id,
        display_name=display or intent.twitch_login,
    )
    context.user_data["ai_sub_flow"] = True

    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass

    dest = intent.dest
    if dest in ("group", "channel"):
        await context.bot.send_message(
            reply_chat_id(update),
            t("ai_sub_group_bind_intro", lang),
            reply_markup=_wizard(lang, back=True),
        )
        analytics.capture(
            user_id, "ai_sub_dest_bind", {"dest": dest}
        )
        return await _prompt_dest_step(
            update, context, lang, phase="final"
        )

    # DM: finish immediately with defaults (no Extras).
    context.user_data["dest_type"] = "dm"
    context.user_data["pending_chat_id"] = user_id
    context.user_data["pending_thread_id"] = None
    result = await _finish_subscription(
        update, context, user_id, user_id, None
    )
    analytics.capture(
        user_id,
        "ai_sub_created",
        {"alert_type": intent.alert_type, "dest": "dm"},
    )
    return result


def _apply_intent_to_wizard_user_data(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    intent: SubscriptionIntent,
    twitch_user_id: str,
    display_name: str,
) -> None:
    kind = intent.alert_type
    context.user_data["alert_type"] = kind
    context.user_data["notify_on_end"] = kind == "end"
    context.user_data["notify_on_category_change"] = kind == "category"
    context.user_data["notify_on_drops"] = False
    context.user_data["delete_other_alerts"] = False
    if kind in ("live", "end", "category"):
        context.user_data["skip_schedule_check"] = True
        context.user_data["notify_on_live"] = kind == "live"
        if kind in ("end", "category"):
            context.user_data["notify_on_live"] = False
    else:
        context.user_data.pop("skip_schedule_check", None)
        context.user_data["notify_on_live"] = False
        context.user_data["notify_on_end"] = False

    platform = (intent.platform or "twitch").strip().lower()
    if platform not in ("", "twitch"):
        context.user_data["external_stream"] = True
        context.user_data["stream_platform"] = platform
        context.user_data["stream_url"] = intent.stream_url
    else:
        context.user_data.pop("external_stream", None)
        context.user_data["stream_platform"] = "twitch"
        context.user_data["stream_url"] = ""

    context.user_data["twitch_username"] = intent.twitch_login
    context.user_data["twitch_user_id"] = twitch_user_id
    context.user_data["twitch_display_name"] = display_name
    context.user_data["message_template"] = intent.message_template or ""
    # Skip Extras: AI MVP creates a basic subscription only.
    context.user_data["advanced_options_done"] = True
    context.user_data["dest_phase"] = "final"


async def go_ai_sub_prompt_from_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """wizard_back from confirm → free-text prompt (abandons draft)."""
    from handlers.wizard import _set_wizard_back

    states = _ai_states()
    for key in (
        "ai_sub_intent",
        "ai_sub_twitch_user_id",
        "ai_sub_twitch_display_name",
        "ai_sub_advanced_note",
        "ai_sub_editing_description",
        "ai_sub_pending",
        "ai_sub_cover_hint",
    ):
        context.user_data.pop(key, None)
    await update.effective_message.reply_text(
        t("ai_sub_prompt", lang),
        reply_markup=ai_sub_prompt_keyboard(lang),
    )
    _set_wizard_back(context, states["AI_SUB_PROMPT"])
    return states["AI_SUB_PROMPT"]


async def go_ai_sub_confirm_from_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """wizard_back from prompt after «Edit description» → restore confirm card."""
    from handlers.wizard import _set_wizard_back

    states = _ai_states()
    intent = intent_from_dict(context.user_data.get("ai_sub_intent"))
    display = str(context.user_data.get("ai_sub_twitch_display_name") or "")
    helix_login = (intent.twitch_login if intent else "") or ""
    if intent is None or not helix_login:
        context.user_data.pop("ai_sub_editing_description", None)
        return await go_ai_sub_prompt_from_back(update, context, lang)

    type_label = _alert_type_label(intent.alert_type, lang)
    dest_lbl = dest_label(intent.dest, lang)
    template = intent.message_template or t("import_default_template", lang)
    card = t(
        "ai_sub_confirm_card",
        lang,
        alert_type=type_label,
        channel=html_escape(display or helix_login),
        login=html_escape(helix_login),
        dest=dest_lbl,
        template=html_escape(template),
    )
    context.user_data.pop("ai_sub_editing_description", None)
    await update.effective_message.reply_text(
        card,
        parse_mode=ParseMode.HTML,
        reply_markup=ai_sub_confirm_keyboard(lang),
        disable_web_page_preview=True,
    )
    _set_wizard_back(context, states["AI_SUB_CONFIRM"])
    return states["AI_SUB_CONFIRM"]
