from __future__ import annotations

import asyncio
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Literal

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import ContextTypes, ConversationHandler, filters

import beta as beta_features
import demo_mode
from db import Database
from i18n import (
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    btn,
    main_menu,
    screen_is_sticky,
    screen_key_for_markup,
    settings_menu,
    t,
    wizard_nav_inline,
)

logger = logging.getLogger(__name__)

# Soft pacing for mass DM sends — keeps under Telegram flood limits.
_BROADCAST_SEND_PAUSE = 0.05
_PAUSE_NOTIFICATIONS_BETA_ID = "pause-notifications"

# Only these may be deleted — never arbitrary group/channel history.
DeleteKind = Literal["bot_own", "user_command", "dm_topic_user"]
_ALLOWED_DELETE_KINDS = frozenset({"bot_own", "user_command", "dm_topic_user"})


async def delete_chat_message(
    bot,
    chat_id: int,
    message_id: int,
    *,
    kind: DeleteKind,
) -> None:
    """Delete a message — bot-owned, user command, or DM alert-topic noise.

    bot_own also covers Telegram service lines for our pin and our
    forum topic reopen/close. dm_topic_user is private alert topics only
    (cleared on the next alert send). Never delete arbitrary group history.
    """
    if kind not in _ALLOWED_DELETE_KINDS:
        raise ValueError(
            f"refusing delete: kind must be bot_own, user_command, or "
            f"dm_topic_user, got {kind!r}"
        )
    await bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))


_SETUP_UI_IDS_KEY = "_setup_ui_ids"
_setup_ui_ctx: ContextVar = ContextVar("setup_ui_ctx", default=None)
_PULSE_SETUP_TEXT = "·"


def _setup_card_ids(query) -> tuple[int, int] | None:
    msg = getattr(query, "message", None) if query is not None else None
    if msg is None:
        return None
    chat_id = getattr(msg, "chat_id", None)
    if chat_id is None:
        chat = getattr(msg, "chat", None)
        chat_id = getattr(chat, "id", None)
    message_id = getattr(msg, "message_id", None)
    if chat_id is None or message_id is None:
        return None
    return int(chat_id), int(message_id)


def remember_setup_ui(context, chat_id, message_id) -> None:
    """Keep bot setup cards so the next step can delete them."""
    if context is None or chat_id is None or message_id is None:
        return
    data = getattr(context, "user_data", None)
    if not isinstance(data, dict):
        return
    pair = (int(chat_id), int(message_id))
    ids = data.setdefault(_SETUP_UI_IDS_KEY, [])
    if pair not in ids:
        ids.append(pair)


def _forget_setup_ui(context, chat_id: int, message_id: int) -> None:
    data = getattr(context, "user_data", None) if context is not None else None
    if not isinstance(data, dict):
        return
    ids = data.get(_SETUP_UI_IDS_KEY)
    if not ids:
        return
    pair = (int(chat_id), int(message_id))
    data[_SETUP_UI_IDS_KEY] = [item for item in ids if item != pair]
    if not data[_SETUP_UI_IDS_KEY]:
        data.pop(_SETUP_UI_IDS_KEY, None)


async def retire_setup_ui(bot, context) -> None:
    """Delete remembered setup cards (previous wizard / edit prompts)."""
    data = getattr(context, "user_data", None) if context is not None else None
    if not isinstance(data, dict):
        return
    ids = list(data.pop(_SETUP_UI_IDS_KEY, []) or [])
    for chat_id, message_id in ids:
        try:
            await delete_chat_message(
                bot, int(chat_id), int(message_id), kind="bot_own"
            )
        except (BadRequest, Forbidden, TelegramError):
            pass
        except Exception:
            logger.exception(
                "setup ui delete failed chat_id=%s message_id=%s",
                chat_id,
                message_id,
            )


async def retire_setup_card(bot, query, context=None) -> None:
    """Delete the previous setup card instead of leaving a ✓ stub.

    If Telegram refuses the delete, fall back to collapsing the card to ✓.
    """
    ids = _setup_card_ids(query)
    deleted = False
    if ids is not None:
        chat_id, message_id = ids
        try:
            await delete_chat_message(bot, chat_id, message_id, kind="bot_own")
            deleted = True
        except (BadRequest, Forbidden, TelegramError):
            pass
        except Exception:
            logger.exception(
                "setup card delete failed chat_id=%s message_id=%s",
                chat_id,
                message_id,
            )
        _forget_setup_ui(context, chat_id, message_id)
    if deleted or query is None:
        return
    try:
        await query.edit_message_text("✓")
    except (BadRequest, Forbidden):
        pass


_extbot_setup_ui_wrapped = False
_message_reply_setup_wrapped = False
# Strong refs so id() cannot be reused after a temporary test handler is GC'd.
_wrapped_setup_handlers: dict[int, object] = {}
_tracked_setup_bots: dict[int, object] = {}


def _setup_handler_wrapped(handler) -> bool:
    return _wrapped_setup_handlers.get(id(handler)) is handler


def _remember_sent_setup_ui(msg, text) -> None:
    ctx = _setup_ui_ctx.get()
    if ctx is None or msg is None:
        return
    if str(text or "") == _PULSE_SETUP_TEXT:
        return
    remember_setup_ui(
        ctx,
        getattr(msg, "chat_id", None),
        getattr(msg, "message_id", None),
    )


def _sent_text(args, kwargs):
    text = kwargs.get("text")
    if text is None and len(args) >= 2:
        text = args[1]
    return text


def install_setup_ui_tracking(bot) -> None:
    """Remember bot messages sent while a setup handler is running."""
    global _extbot_setup_ui_wrapped
    try:
        from telegram.ext import ExtBot
    except Exception:
        ExtBot = None  # type: ignore[misc,assignment]
    if ExtBot is not None and isinstance(bot, ExtBot):
        if _extbot_setup_ui_wrapped:
            return
        orig = ExtBot.send_message

        async def send_message(self, *args, **kwargs):
            msg = await orig(self, *args, **kwargs)
            _remember_sent_setup_ui(msg, _sent_text(args, kwargs))
            return msg

        ExtBot.send_message = send_message  # type: ignore[method-assign]
        _extbot_setup_ui_wrapped = True
        _wrap_message_reply_text()
        return

    if _tracked_setup_bots.get(id(bot)) is bot:
        return
    orig = bot.send_message

    async def _tracked_send(*args, **kwargs):
        msg = await orig(*args, **kwargs)
        _remember_sent_setup_ui(msg, _sent_text(args, kwargs))
        return msg

    bot.send_message = _tracked_send
    _tracked_setup_bots[id(bot)] = bot
    _wrap_message_reply_text()


def _wrap_message_reply_text() -> None:
    """If a setup card was deleted, reply_text falls back to send_message."""
    global _message_reply_setup_wrapped
    if _message_reply_setup_wrapped:
        return
    from telegram import Message

    orig = Message.reply_text

    async def reply_text(self, *args, **kwargs):
        try:
            return await orig(self, *args, **kwargs)
        except BadRequest:
            if _setup_ui_ctx.get() is None:
                raise
            text = kwargs.get("text")
            if text is None and args:
                text = args[0]
            send_kwargs = {
                k: v
                for k, v in kwargs.items()
                if k
                not in {
                    "text",
                    "reply_parameters",
                    "reply_to_message_id",
                    "allow_sending_without_reply",
                    "do_quote",
                }
            }
            chat_id = getattr(self, "chat_id", None)
            if chat_id is None:
                chat = getattr(self, "chat", None)
                chat_id = getattr(chat, "id", None)
            return await self.get_bot().send_message(chat_id, text, **send_kwargs)

    Message.reply_text = reply_text  # type: ignore[method-assign]
    _message_reply_setup_wrapped = True


def wrap_setup_handler(handler):
    """On user input, drop previous setup cards; remember new bot prompts."""
    if _setup_handler_wrapped(handler):
        return handler
    inner = handler.callback

    async def _callback(update, context):
        token = _setup_ui_ctx.set(context)
        msg = getattr(update, "effective_message", None)
        try:
            if (
                getattr(update, "callback_query", None) is None
                and msg is not None
            ):
                await retire_setup_ui(context.bot, context)
            result = await inner(update, context)
            query = getattr(update, "callback_query", None)
            ids = _setup_card_ids(query)
            if ids is not None:
                remember_setup_ui(context, ids[0], ids[1])
            return result
        finally:
            _setup_ui_ctx.reset(token)

    _callback.__wrapped__ = inner
    _callback.__name__ = getattr(inner, "__name__", "_callback")
    handler.callback = _callback
    _wrapped_setup_handlers[id(handler)] = handler
    return handler


_SETUP_ENTRY_CALLBACKS = frozenset(
    {
        "start_new_subscription",
        "start_watch_lucky",
        "start_drops_from_digest",
        "on_twitch_link_start",
        "on_welcome_demo_offer_new",
        "on_wizard_draft_remind_go",
        "on_welcome_start_new",
        "start_release_from_game_remind",
        "start_manual_template_setup",
        "on_edit_pick",
        "start_edit_template",
        "start_edit_top_donations",
        "start_edit_image",
        "delete_edit_image",
        "start_edit_ignore_keywords",
        "start_edit_category_filter",
        "start_edit_custom_buttons",
        "start_edit_multistream",
        "start_edit_faceit",
        "start_edit_dest",
        "start_edit_delay",
        "start_edit_schedule_reminder",
        "start_edit_schedule_cancel",
        "start_edit_collab",
        "start_edit_repeat_mute",
        "start_edit_repeats",
        "start_edit_overlap",
        "start_edit_game_field",
        "start_edit_release_days",
        "start_edit_release_platforms",
        "start_giveaway_watch_wizard",
        "start_faceit_streamer_wizard",
        "start_edit_giveaway_watch_platforms",
        "start_edit_giveaway_watch_discount",
    }
)


def _handler_callback_name(handler) -> str:
    cb = getattr(handler, "callback", None)
    inner = getattr(cb, "__wrapped__", None)
    target = inner if inner is not None else cb
    return str(getattr(target, "__name__", "") or "")


def wrap_setup_conversation(conv, *, states) -> None:
    """Apply setup-card cleanup to alert wizard / edit conversation states."""
    allowed = frozenset(states)
    for handler in list(getattr(conv, "entry_points", []) or []):
        if _handler_callback_name(handler) in _SETUP_ENTRY_CALLBACKS:
            wrap_setup_handler(handler)
    for state, handlers in (getattr(conv, "states", None) or {}).items():
        if state not in allowed:
            continue
        for handler in handlers:
            wrap_setup_handler(handler)
    for handler in list(getattr(conv, "fallbacks", []) or []):
        wrap_setup_handler(handler)


def reply_chat_id(update) -> int:
    """Chat to reply in — current conversation, not the user's private DM."""
    if update.effective_chat is not None:
        return int(update.effective_chat.id)
    query = update.callback_query
    if query and query.message:
        return int(query.message.chat_id)
    return int(update.effective_user.id)


def is_private_chat(update) -> bool:
    chat = update.effective_chat
    if chat is not None:
        return chat.type == ChatType.PRIVATE
    query = update.callback_query
    if query and query.message and query.message.chat:
        return query.message.chat.type == ChatType.PRIVATE
    return True


def chat_context_properties(update) -> dict[str, int | str]:
    """PostHog-friendly chat context for exception reports."""
    props: dict[str, int | str] = {}
    chat = update.effective_chat
    if chat is None and update.callback_query and update.callback_query.message:
        chat = update.callback_query.message.chat
    if chat is not None:
        props["chat_id"] = int(chat.id)
        props["chat_type"] = str(chat.type)
    return props


# Sticky main-menu keyboards must not linger in groups (Android caches them).
_GROUP_KEYBOARD_REMOVE = ReplyKeyboardRemove()


async def reply_setup_private_only(
    update, lang: str, *, bot=None, user_id: int | None = None
) -> None:
    """Tell a chat admin that setup is DM-only — privately when possible.

    Callback path: ephemeral reply with only callback_query_id (no
    receiver_user_id; Bot API 10.3+), then answerCallbackQuery.
    Slash/text path: ephemeral via receiver_user_id; public reply fallback.
    """
    from ephemeral import send_ephemeral_text

    text = t("setup_private_only", lang)
    chat_id = reply_chat_id(update)
    if update.callback_query:
        query = update.callback_query
        if bot is not None:
            await send_ephemeral_text(
                bot,
                chat_id,
                text,
                callback_query_id=str(query.id),
                reply_markup=_GROUP_KEYBOARD_REMOVE,
            )
        try:
            await query.answer()
        except BadRequest:
            pass
        # Sticky ReplyKeyboard may still linger for others — pulse-clear.
        if bot is not None:
            await clear_group_reply_keyboard(bot, chat_id)
        return
    if update.effective_message is None:
        return
    if bot is not None and user_id is not None:
        handle = await send_ephemeral_text(
            bot,
            chat_id,
            text,
            user_id,
            reply_markup=_GROUP_KEYBOARD_REMOVE,
        )
        if handle is not None:
            return
    await update.effective_message.reply_text(
        text, reply_markup=_GROUP_KEYBOARD_REMOVE
    )


async def clear_group_reply_keyboard(bot, chat_id: int) -> None:
    """Drop a sticky reply keyboard in a group/channel without leaving a visible msg."""
    from message_fx import message_fx_disabled

    with message_fx_disabled():
        for attempt in range(3):
            try:
                msg = await bot.send_message(
                    chat_id, "·", reply_markup=_GROUP_KEYBOARD_REMOVE
                )
                await asyncio.sleep(0.35)
                try:
                    await delete_chat_message(
                        bot, chat_id, msg.message_id, kind="bot_own"
                    )
                except (BadRequest, Forbidden):
                    pass
                return
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
            except NetworkError:
                if attempt + 1 >= 3:
                    logger.warning(
                        "Clear group reply keyboard failed for %s after retries",
                        chat_id,
                    )
                    return
                await asyncio.sleep(0.5 * (attempt + 1))
            except (BadRequest, Forbidden):
                return
            except Exception:
                logger.exception(
                    "Clear group reply keyboard failed for %s", chat_id
                )
                return


# ponytail: in-memory; one hint per (chat, chat-admin user) until restart
_group_setup_notified: set[tuple[int, int]] = set()

# Slash commands that configure or control the bot — DM only. /when is allowed in groups.
GROUP_DM_ONLY_COMMANDS = (
    "start",
    "new",
    "import",
    "list",
    "history",
    "other",
    "etc",
    "chat",
    "help",
    "cancel",
    "schedule",
    "feedback",
    "settings",
    "admin",
    "stats",
    "reload_locales",
)


def reset_group_setup_notified() -> None:
    _group_setup_notified.clear()


def should_send_group_setup_hint(chat_id: int, user_id: int) -> bool:
    """One private-only hint per (chat, user) for Telegram chat admins."""
    key = (chat_id, user_id)
    if key in _group_setup_notified:
        return False
    _group_setup_notified.add(key)
    return True


async def user_is_telegram_chat_admin(bot, chat_id: int, user_id: int) -> bool:
    """True if user is owner/administrator of the Telegram chat."""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except (BadRequest, Forbidden):
        return False
    except Exception:
        logger.exception(
            "getChatMember failed for user %s in chat %s", user_id, chat_id
        )
        return False
    return member.status in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    )


async def _ack_callback_quietly(update) -> None:
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except BadRequest:
            pass


async def handle_group_setup_rejection(
    update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Block all bot management in group/channel. Returns True if consumed.

    Non-admins: silent. Chat admins: one-time «management only in DM» hint.
    Never runs the underlying command.
    """
    if is_private_chat(update):
        return False
    user = update.effective_user
    if user is None:
        await _ack_callback_quietly(update)
        return True
    user_id = user.id
    chat_id = reply_chat_id(update)
    is_chat_admin = await user_is_telegram_chat_admin(
        context.bot, chat_id, user_id
    )
    if not is_chat_admin:
        await _ack_callback_quietly(update)
        # Clear sticky menu left by an older /help (or similar) in this chat.
        await clear_group_reply_keyboard(context.bot, chat_id)
        return True
    if not should_send_group_setup_hint(chat_id, user_id):
        await _ack_callback_quietly(update)
        await clear_group_reply_keyboard(context.bot, chat_id)
        return True
    db: Database = context.application.bot_data["db"]
    lang = bot_admin_lang(db)
    import analytics

    analytics.capture(
        user_id,
        "group_setup_private_hint",
        {
            "chat_id": chat_id,
            **chat_context_properties(update),
            "is_chat_admin": True,
            "is_bot_admin": _is_admin(user_id),
            "lang": lang,
        },
    )
    await reply_setup_private_only(
        update, lang, bot=context.bot, user_id=user_id
    )
    return True


def dm_only_conv_entry(handler):
    """ConversationHandler entry: refuse bot setup in group/channel chats."""

    async def wrapped(update, context: ContextTypes.DEFAULT_TYPE):
        if is_private_chat(update):
            return await handler(update, context)
        await handle_group_setup_rejection(update, context)
        return ConversationHandler.END

    wrapped.__wrapped__ = handler
    wrapped.__name__ = getattr(handler, "__name__", "wrapped")
    return wrapped


def _pause_notifications_enabled(db: Database, user_id: int) -> bool:
    return beta_features.is_enabled(db, user_id, _PAUSE_NOTIFICATIONS_BETA_ID)


def _user_notifications_paused(db: Database, user_id: int) -> bool:
    if not _pause_notifications_enabled(db, user_id):
        return False
    until = db.get_notifications_paused_until(user_id)
    return until > int(datetime.now(timezone.utc).timestamp())


def _menu(lang: str, user_id: int) -> ReplyKeyboardMarkup:
    # Admin stays on the reply keyboard in demo; exit demo is inline under Admin.
    return main_menu(
        lang,
        is_admin=_is_admin(user_id),
        demo_active=False,
    )


def _wizard(lang: str, *, back: bool = True) -> InlineKeyboardMarkup:
    """Wizard Cancel/Back as inline — sticky reply keyboard stays main_menu."""
    return wizard_nav_inline(lang, back=back)


def _edit_step_nav(lang: str) -> InlineKeyboardMarkup:
    """Edit sub-step nav: Back → subscription edit menu, Cancel → exit."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("wizard_back", lang), callback_data="edit_nav:back"
                ),
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="wizard_nav:cancel"
                ),
            ]
        ]
    )


def _coerce_main_reply_keyboard(
    reply_markup: ReplyKeyboardMarkup | ReplyKeyboardRemove | None,
    *,
    chat_id: int,
    user_id: int | None = None,
    lang: str | None = None,
) -> ReplyKeyboardMarkup | ReplyKeyboardRemove | None:
    """Private chats may only sticky main_menu; coerce accidental submenus.

    The i18n screen registry declares which screen is sticky. Callers often
    pass ``_menu(lang, user_id)`` without ``lang=`` on pulse, so any supported
    locale of a sticky screen is accepted and nothing else is.
    """
    if reply_markup is None or isinstance(reply_markup, ReplyKeyboardRemove):
        return reply_markup
    if not isinstance(reply_markup, ReplyKeyboardMarkup):
        return reply_markup
    uid = int(user_id) if user_id is not None else int(chat_id)
    if screen_is_sticky(screen_key_for_markup(reply_markup, sticky_only=True)):
        return reply_markup
    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    logger.warning(
        "Coerced non-main sticky reply keyboard for chat_id=%s to main_menu",
        chat_id,
    )
    return _menu(locale, uid)


async def send_reply_keyboard_menu(
    bot,
    chat_id: int,
    text: str,
    reply_markup: ReplyKeyboardMarkup,
    *,
    parse_mode: str | None = None,
    db: Database | None = None,
    user_id: int | None = None,
    lang: str | None = None,
) -> None:
    """Post a reply-keyboard menu into General (no message_thread_id).

    Only main_menu is allowed as sticky; other markups are coerced.
    Topic keyboard strip is only via
    strip_alert_topic_reply_keyboards(..., force=True) on topics enable.
    """
    _ = db
    markup = _coerce_main_reply_keyboard(
        reply_markup, chat_id=int(chat_id), user_id=user_id, lang=lang
    )
    kwargs: dict = {"reply_markup": markup}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    await bot.send_message(int(chat_id), text, **kwargs)


async def _pulse_reply_keyboard(
    bot,
    chat_id: int,
    reply_markup: ReplyKeyboardMarkup,
    *,
    db: Database | None = None,
    user_id: int | None = None,
    lang: str | None = None,
) -> None:
    """Set reply keyboard in General without leaving a visible chat message."""
    from message_fx import message_fx_disabled

    _ = db
    markup = _coerce_main_reply_keyboard(
        reply_markup, chat_id=int(chat_id), user_id=user_id, lang=lang
    )

    # Draft/typing wrap can race with an immediate delete on some clients and
    # leave the reply keyboard collapsed after inline-only DMs (bot_update).
    # No message_thread_id — General only.
    with message_fx_disabled():
        for attempt in range(3):
            try:
                msg = await bot.send_message(chat_id, "·", reply_markup=markup)
                # Brief pause so the client applies ReplyKeyboard before delete.
                await asyncio.sleep(0.35)
                try:
                    await delete_chat_message(
                        bot, chat_id, msg.message_id, kind="bot_own"
                    )
                except (BadRequest, Forbidden):
                    pass
                return
            except RetryAfter as exc:
                await asyncio.sleep(float(exc.retry_after) + 0.5)
            except NetworkError:
                if attempt + 1 >= 3:
                    logger.warning(
                        "Pulse reply keyboard failed for %s after retries", chat_id
                    )
                    return
                await asyncio.sleep(0.5 * (attempt + 1))
            except (BadRequest, Forbidden):
                return
            except Exception:
                logger.exception("Pulse reply keyboard failed for %s", chat_id)
                return


async def _pulse_wizard_keyboard(
    bot, chat_id: int, lang: str, *, back: bool = True, user_id: int | None = None
) -> None:
    """Refresh main reply keyboard during wizards (Cancel/Back are inline)."""
    _ = back
    uid = int(user_id) if user_id is not None else int(chat_id)
    await _pulse_reply_keyboard(
        bot, chat_id, _menu(lang, uid), user_id=uid, lang=lang
    )


def _btn_filter(key: str) -> filters.Regex:
    from i18n import menu_button_texts

    # Include legacy labels: Android often keeps a sticky keyboard after renames.
    texts = "|".join(re.escape(label) for label in sorted(menu_button_texts(key)))
    if key == "beta_mode":
        return filters.Regex(rf"^({texts})( \(\d+/\d+\))?$")
    return filters.Regex(f"^({texts})$")


_NON_PRIVATE = ~filters.ChatType.PRIVATE


def group_setup_menu_filter():
    """Reply-keyboard bot controls — DM only. /when (and its free text) stay allowed."""
    return _NON_PRIVATE & (
        filters.UpdateType.MESSAGE
        & (
            _btn_filter("manage")
            | _btn_filter("import_twitch")
            | _btn_filter("list")
            | _btn_filter("cart")
            | _btn_filter("edit")
            | _btn_filter("delete")
            | _btn_filter("pause_notifications")
            | _btn_filter("alert_history")
            | _btn_filter("other")
            | _btn_filter("chat")
            | _btn_filter("feedback")
            | _btn_filter("back")
            | _btn_filter("settings")
            | _btn_filter("bot_settings")
            | _btn_filter("premium")
            | _btn_filter("auth_tokens")
            | _btn_filter("auth_tokens_revoke_twitch")
            | _btn_filter("auth_tokens_revoke_donationalerts")
            | _btn_filter("topics_support")
            | _btn_filter("team_work")
            | _btn_filter("partner")
            | _btn_filter("partner_stats")
            | _btn_filter("partner_link")
            | _btn_filter("partner_withdraw")
            | _btn_filter("partner_withdrawals")
            | _btn_filter("back_settings")
            | _btn_filter("back_bot_settings")
            | _btn_filter("admin_withdrawals")
            | _btn_filter("new")
            | _btn_filter("watch")
            | _btn_filter("game_info")
            | _btn_filter("channel_stats")
            | _btn_filter("audio_watch")
            | _btn_filter("create_schedule")
            | _btn_filter("language")
            | _btn_filter("sys_notifications")
            | _btn_filter("ignored_words")
            | _btn_filter("whisper_alerts")
            | _btn_filter("follow_monitor")
            | _btn_filter("ai_clips")
            | _btn_filter("sync_subs")
            | _btn_filter("default_alert_settings")
            | _btn_filter("beta_mode")
            | _btn_filter("admin")
            | _btn_filter("broadcast")
            | _btn_filter("broadcast_new")
            | _btn_filter("scheduled_broadcasts")
            | _btn_filter("sent_broadcasts")
            | _btn_filter("stats")
            | _btn_filter("reload_locales")
            | _btn_filter("demo")
            | _btn_filter("wizard_cancel")
            | _btn_filter("wizard_back")
        )
    )


GROUP_SETUP_CALLBACK_PATTERN = (
    r"^(import_mode:|sync:|edit_f:|edit_g:|edit_set:|watch:|alert_type:|new_sub_other:|premium_gate:|"
    r"menu_other:|menu_settings:|menu_admin:|menu_bot_settings:|chat_team:|menu_auth:|menu_partner:|menu_broadcast:|menu_subs:|wizard_nav:|"
    r"dup:|dest:|strip_name:|image_ask:|image_pos:|ignore_keywords:|"
    r"template_typo:|stored_typo_fix:|list_type:|list_steam_sync:|delete_|enable_all|toggle:|sub_toggle:|alert_pause:|"
    r"sys_updates:|sys_availability:|sys_other:|sys_promo:|sys_sync:|sys_beta:|"
    r"whisper_alerts:|follow_monitor:|ai_clips:|audio_watch:|vod_proxy:|beta_mode:|premium:|alert_history:|lang:(?!cancel)|"
    r"sb_edit:|sb_sched:|import_oauth:|twitch_link:|gv:|topics:|setup_test:)"
)


def _settings_kb(lang: str, db: Database, user_id: int) -> ReplyKeyboardMarkup:
    enrolled, total = beta_features.enrollment_counts(db, user_id)
    return settings_menu(lang, beta_enrolled=enrolled, beta_total=total)


def _settings_inline(lang: str, db: Database, user_id: int):
    from i18n import settings_menu_inline

    enrolled, total = beta_features.enrollment_counts(db, user_id)
    return settings_menu_inline(lang, beta_enrolled=enrolled, beta_total=total)


def _is_admin(user_id: int) -> bool:
    from config import ADMIN_USER_IDS

    return user_id in ADMIN_USER_IDS


def _can_use_admin_tools(user_id: int) -> bool:
    return _is_admin(user_id) and not demo_mode.is_active(user_id)


def _user_lang(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str:
    db: Database = context.application.bot_data["db"]
    return db.get_user_locale(user_id) or DEFAULT_LOCALE


def bot_admin_lang(db: Database) -> str:
    """Locale for public group/channel replies — first bot admin with a saved locale."""
    from config import ADMIN_USER_IDS

    for admin_id in sorted(ADMIN_USER_IDS):
        loc = db.get_user_locale(admin_id)
        if loc:
            return loc
    return DEFAULT_LOCALE


def reply_lang(context: ContextTypes.DEFAULT_TYPE, update, user_id: int) -> str:
    """DM → caller locale; group/channel → bot admin locale."""
    if is_private_chat(update):
        return _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    return bot_admin_lang(db)


def _is_link_preview_disabled(message) -> bool:
    opts = message.link_preview_options
    return bool(opts and opts.is_disabled)


# Entities that require HTML when re-sent (custom emoji ids live only here).
_TEMPLATE_HTML_ENTITY_TYPES = frozenset(
    {
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "spoiler",
        "code",
        "pre",
        "text_link",
        "text_mention",
        "custom_emoji",
        "blockquote",
        "expandable_blockquote",
    }
)


def message_text_for_template(message) -> str:
    """Plain text, or HTML when the message has formatting / custom emoji.

    Telegram puts only the fallback glyph in ``message.text`` (e.g. 😀); the
    premium ``custom_emoji_id`` is in entities. Always using ``text_html`` would
    also escape bare ``&`` / ``<`` and break plain templates sent without
    parse_mode — so HTML is used only when formatting entities are present.
    """
    plain = (getattr(message, "text", None) or "").strip()
    ents = getattr(message, "entities", None) or ()
    if not plain:
        # Photo captions: same formatting rules as plain message text.
        plain = (getattr(message, "caption", None) or "").strip()
        ents = getattr(message, "caption_entities", None) or ()
    if not plain:
        return ""
    if any(getattr(e, "type", None) in _TEMPLATE_HTML_ENTITY_TYPES for e in ents):
        html_text = getattr(message, "text_html", None)
        if not html_text:
            html_text = getattr(message, "caption_html", None)
        raw = (html_text or plain).strip()
    else:
        raw = plain
    from twitch import normalize_template_html

    return normalize_template_html(raw)


def _inline_btn_label(text: str, *, limit: int = 64) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _split_telegram_text(text: str, *, limit: int = 4096) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    return chunks


def oauth_legal_suffix(lang: str) -> str:
    """Privacy + Twitch non-affiliation footer for OAuth authorize prompts."""
    from config import PUBLIC_BASE_URL

    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    parts = [t("oauth_privacy_notice", loc), t("twitch_not_affiliated", loc)]
    base = (PUBLIC_BASE_URL or "").rstrip("/")
    if base:
        parts.append(t("oauth_privacy_link", loc, url=f"{base}/privacy?lang={loc}"))
    return "\n\n" + "\n\n".join(parts)


def with_oauth_legal(text: str, lang: str) -> str:
    return (text or "").rstrip() + oauth_legal_suffix(lang)


async def _send_dm_html(
    bot,
    db: Database,
    uid: int,
    message: str,
    *,
    reply_markup=None,
    disable_web_page_preview: bool = False,
    disable_notification: bool = False,
    return_message_id: bool = False,
    outbound_kind: str = "system_dm",
) -> str | tuple[str, int | None]:
    """Send one DM. Returns 'sent', 'blocked', or 'failed' (optionally with message_id).

    ``outbound_kind`` is stored for ``bot_blocked`` context (e.g. ``twitch_status``,
    ``broadcast:16``) — surfaces as ``last_bot_message_kind`` / Forbidden ``source``.
    """
    kind = (outbound_kind or "system_dm").strip() or "system_dm"
    if _user_notifications_paused(db, uid):
        return ("sent", None) if return_message_id else "sent"
    kwargs: dict = {}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if disable_web_page_preview:
        kwargs["disable_web_page_preview"] = True
    if disable_notification:
        kwargs["disable_notification"] = True

    async def _deliver() -> object | None:
        from message_fx import message_fx_disabled

        # Mass/system DMs: no typing/draft (flood + latency).
        with message_fx_disabled():
            try:
                return await bot.send_message(
                    uid, message, parse_mode=ParseMode.HTML, **kwargs
                )
            except BadRequest:
                return await bot.send_message(uid, message, **kwargs)

    def _result(status: str, msg: object | None = None) -> str | tuple[str, int | None]:
        if status == "sent":
            from outbound_messages import note_outbound

            note_outbound(uid, kind)
        if return_message_id:
            mid = getattr(msg, "message_id", None)
            return status, int(mid) if mid is not None else None
        return status

    try:
        msg = await _deliver()
        return _result("sent", msg)
    except RetryAfter as exc:
        await asyncio.sleep(float(exc.retry_after) + 0.5)
        try:
            msg = await _deliver()
            return _result("sent", msg)
        except Forbidden as retry_exc:
            if "blocked" in str(retry_exc).lower():
                from handlers.delivery import apply_user_blocked

                apply_user_blocked(db, uid, source=kind)
                return _result("blocked")
            logger.warning("Broadcast to %s failed after RetryAfter: %s", uid, retry_exc)
            return _result("failed")
        except TelegramError as retry_exc:
            logger.warning("Broadcast to %s failed after RetryAfter: %s", uid, retry_exc)
            return _result("failed")
    except Forbidden as exc:
        if "blocked" in str(exc).lower():
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, uid, source=kind)
            return _result("blocked")
        logger.warning("Broadcast to %s failed: %s", uid, exc)
        return _result("failed")
    except TelegramError as exc:
        # No other branch repeats the send: after a transport error the message may
        # already have been delivered, and a duplicate DM is worse than a lost one.
        logger.warning("Broadcast to %s failed (%s): %s", uid, kind, exc)
        return _result("failed")

