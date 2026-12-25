"""Chat team work: let non-admin subscribers bind stream alerts to a chat."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, Forbidden
from telegram.ext import ApplicationHandlerStop, ContextTypes

from bot_helpers import _user_lang, reply_chat_id
from db import Database
from handlers.admin_subscription_lookup import _candidate_label, _resolve_target
from i18n import btn, is_menu_button, t

logger = logging.getLogger(__name__)

_CHAT_KEY = "chat_team_chat_id"
_LOOKUP_FLAG = "chat_team_lookup"
_TG_DESTS = frozenset({"chat", "channel", "group"})


def _clear_team_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(_CHAT_KEY, None)
    context.user_data.pop(_LOOKUP_FLAG, None)


def _back_bot_settings_row(lang: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(
            btn("back_bot_settings", lang),
            callback_data="menu_bot_settings:show",
        )
    ]


def _back_chats_row(lang: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(
            btn("back_bot_settings", lang),
            callback_data="chat_team:chats",
        )
    ]


async def _user_can_manage_chat(bot, chat_id: int, user_id: int) -> bool:
    from handlers.wizard import _user_can_manage_chat as _impl

    return (await _impl(bot, chat_id, user_id)) is True


async def _chat_title(bot, chat_id: int) -> str | None:
    try:
        chat = await bot.get_chat(chat_id)
    except (BadRequest, Forbidden):
        return None
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
        return None
    title = (getattr(chat, "title", None) or getattr(chat, "full_name", None) or "").strip()
    username = (getattr(chat, "username", None) or "").strip()
    if title:
        return title
    if username:
        return f"@{username}"
    return str(chat_id)


def _owner_dest_chat_ids(db: Database, user_id: int) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for sub in db.get_subscriptions_by_owner(user_id):
        dest = (sub.dest_type or "").strip().lower()
        chat_id = int(sub.chat_id or 0)
        if dest not in _TG_DESTS or chat_id == 0 or chat_id == int(user_id):
            continue
        if chat_id in seen:
            continue
        seen.add(chat_id)
        out.append(chat_id)
    for chat_id in db.list_chat_ids_granted_by(user_id):
        if chat_id in seen or chat_id == 0:
            continue
        seen.add(chat_id)
        out.append(chat_id)
    return out


async def list_manageable_team_chats(
    bot, db: Database, user_id: int
) -> list[tuple[int, str]]:
    chats: list[tuple[int, str]] = []
    for chat_id in _owner_dest_chat_ids(db, user_id):
        title = await _chat_title(bot, chat_id)
        if not title:
            continue
        if not await _user_can_manage_chat(bot, chat_id, user_id):
            continue
        chats.append((chat_id, title))
    return chats


async def _publisher_label(bot, db: Database, user_id: int) -> str:
    try:
        chat = await bot.get_chat(user_id)
    except Exception:
        chat = None
    username = ""
    name = ""
    if chat is not None:
        username = (getattr(chat, "username", "") or "").strip()
        name = (getattr(chat, "full_name", "") or "").strip()
        if username:
            db.remember_username(user_id, username)
        first = (getattr(chat, "first_name", "") or "").strip()
        last = (getattr(chat, "last_name", "") or "").strip()
        if first or last:
            db.remember_display_name(user_id, first, last)
    if username:
        return f"@{username}"
    if name:
        return name
    return str(user_id)


async def _non_admin_publishers(
    bot, db: Database, chat_id: int
) -> list[tuple[int, str]]:
    rows: list[tuple[int, str]] = []
    for uid in db.list_chat_publishers(chat_id):
        try:
            member = await bot.get_chat_member(chat_id, uid)
            if member.status in (
                ChatMemberStatus.OWNER,
                ChatMemberStatus.ADMINISTRATOR,
            ):
                continue
        except (BadRequest, Forbidden):
            pass
        rows.append((uid, await _publisher_label(bot, db, uid)))
    return rows


def _chats_keyboard(
    lang: str, chats: list[tuple[int, str]]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if chats:
        for chat_id, title in chats:
            rows.append(
                [
                    InlineKeyboardButton(
                        title[:64],
                        callback_data=f"chat_team:chat:{int(chat_id)}",
                    )
                ]
            )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("welcome_new", lang),
                    callback_data="chat_team:new",
                )
            ]
        )
    rows.append(_back_bot_settings_row(lang))
    return InlineKeyboardMarkup(rows)


def _users_keyboard(
    lang: str, chat_id: int, users: list[tuple[int, str]]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for uid, label in users:
        rows.append(
            [
                InlineKeyboardButton(
                    f"🗑 {label}"[:64],
                    callback_data=f"chat_team:del:{int(chat_id)}:{int(uid)}",
                )
            ]
        )
    rows.append(_back_chats_row(lang))
    return InlineKeyboardMarkup(rows)


def _name_candidates_markup(hits: list[dict], lang: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                _candidate_label(hit)[:64],
                callback_data=f"chat_team:pick:{int(hit['user_id'])}",
            )
        ]
        for hit in hits
    ]
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang),
                callback_data="chat_team:chat_back",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _send_or_edit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    markup: InlineKeyboardMarkup,
) -> None:
    query = update.callback_query
    if query is not None:
        try:
            await query.edit_message_text(text, reply_markup=markup)
            return
        except BadRequest:
            pass
    await context.bot.send_message(
        reply_chat_id(update), text, reply_markup=markup
    )


async def open_chat_team_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    _clear_team_state(context)
    chats = await list_manageable_team_chats(context.bot, db, user_id)
    intro = t("chat_team_intro", lang)
    if chats:
        text = f"{intro}\n\n{t('chat_team_pick_chat', lang)}"
    else:
        text = f"{intro}\n\n{t('chat_team_need_sub', lang)}"
    await _send_or_edit(update, context, text, _chats_keyboard(lang, chats))


async def _show_chat_users(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not await _user_can_manage_chat(context.bot, chat_id, user_id):
        await open_chat_team_menu(update, context)
        return
    users = await _non_admin_publishers(context.bot, db, chat_id)
    context.user_data[_CHAT_KEY] = int(chat_id)
    context.user_data[_LOOKUP_FLAG] = True
    text = t("chat_team_user_prompt", lang)
    if users:
        text = f"{text}\n\n{t('chat_team_user_delete_hint', lang)}"
    await _send_or_edit(
        update, context, text, _users_keyboard(lang, chat_id, users)
    )


async def _grant_publisher(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    target_id: int,
) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = int(context.user_data.get(_CHAT_KEY) or 0)
    if not chat_id or not await _user_can_manage_chat(context.bot, chat_id, user_id):
        _clear_team_state(context)
        await open_chat_team_menu(update, context)
        return
    db.add_chat_publisher(chat_id, int(target_id), user_id)
    label = await _publisher_label(context.bot, db, int(target_id))
    await context.bot.send_message(
        reply_chat_id(update),
        t("chat_team_added", lang, user=label),
    )
    await _show_chat_users(update, context, chat_id)


async def on_chat_team_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    data = query.data or ""
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]

    if data in ("chat_team:chats", "menu_bot_settings:team"):
        if data == "menu_bot_settings:team":
            from handlers.settings import _ack_inline_panel

            await _ack_inline_panel(query)
            await open_chat_team_menu(update, context)
            return
        await open_chat_team_menu(update, context)
        return

    if data == "chat_team:chat_back":
        chat_id = int(context.user_data.get(_CHAT_KEY) or 0)
        if chat_id:
            await _show_chat_users(update, context, chat_id)
        else:
            await open_chat_team_menu(update, context)
        return

    if data.startswith("chat_team:chat:"):
        chat_id = int(data.split(":")[-1])
        await _show_chat_users(update, context, chat_id)
        return

    if data.startswith("chat_team:del:"):
        _, _, chat_raw, uid_raw = data.split(":", 3)
        chat_id = int(chat_raw)
        target_id = int(uid_raw)
        if await _user_can_manage_chat(context.bot, chat_id, user_id):
            db.remove_chat_publisher(chat_id, target_id)
        await _show_chat_users(update, context, chat_id)
        return

    if data.startswith("chat_team:pick:"):
        target_id = int(data.split(":")[-1])
        await _grant_publisher(update, context, target_id)
        return


async def on_chat_team_new_subscription(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.settings import _ack_inline_panel
    from handlers.wizard import start_new_subscription

    query = update.callback_query
    if query is not None:
        try:
            await query.answer()
        except Exception:
            logger.debug("chat team new-sub ack failed", exc_info=True)
        await _ack_inline_panel(query)
    _clear_team_state(context)
    return await start_new_subscription(update, context)


async def handle_chat_team_lookup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not context.user_data.get(_LOOKUP_FLAG):
        return
    message = update.effective_message
    if message is None:
        return
    text = (message.text or "").strip()
    if text and is_menu_button(text):
        _clear_team_state(context)
        return
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = int(context.user_data.get(_CHAT_KEY) or 0)
    if not chat_id or not await _user_can_manage_chat(context.bot, chat_id, user_id):
        _clear_team_state(context)
        return
    target_id, name_hits, name_query = await _resolve_target(
        context.bot, db, message
    )
    if target_id is not None:
        await _grant_publisher(update, context, target_id)
        raise ApplicationHandlerStop
    if name_hits:
        await message.reply_text(
            t("admin_sub_name_matches", lang, query=name_query or "—"),
            reply_markup=_name_candidates_markup(name_hits, lang),
        )
        raise ApplicationHandlerStop
    await message.reply_text(
        t("admin_sub_not_found", lang),
        reply_markup=_users_keyboard(
            lang,
            chat_id,
            await _non_admin_publishers(context.bot, db, chat_id),
        ),
    )
    raise ApplicationHandlerStop
