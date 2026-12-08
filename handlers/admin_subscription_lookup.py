"""Admin lookup: premium status + every subscription of one Telegram user.

The admin taps «Подписка» in the Admin panel, then sends a numeric Telegram ID,
an @username / t.me link, or forwards a message from that user.

Invite links for private chats/channels: **read only** via ``Chat.invite_link``
from ``get_chat``. Never call ``export_chat_invite_link``,
``create_chat_invite_link``, or ``revoke_chat_invite_link`` here (or for this
admin lookup) — exporting rotates the channel's primary invite.
"""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timezone

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageOriginHiddenUser,
    MessageOriginUser,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import ApplicationHandlerStop, ContextTypes

import premium as prem
from bot_helpers import _can_use_admin_tools, _user_lang, reply_chat_id
from db import Database, Subscription
from i18n import btn, t

logger = logging.getLogger(__name__)

_LOOKUP_FLAG = "admin_sub_lookup"
_CHUNK_LIMIT = 3800
_VALUE_LIMIT = 48
_TEMPLATE_VALUE_LIMIT = 300

_TABLE_FIELDS = (
    "id",
    "owner_id",
    "twitch_username",
    "twitch_user_id",
    "twitch_link",
    "dest_type",
    "chat_id",
    "chat_title",
    "chat_username",
    "chat_link",
    "invite_link",
    "thread_id",
    "enabled",
    "delivery_paused",
    "disable_notification",
    "manual_template",
    "message_template",
    "notify_on_live",
    "notify_on_end",
    "notify_on_category_change",
    "notify_on_drops",
    "delay_minutes",
    "created_at",
)

_LINK_FIELDS = frozenset({"chat_link", "twitch_link", "invite_link"})
_LINK_VALUE_LIMIT = 96

def _esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def _flag(value: object) -> str:
    return "true" if bool(value) else "false"


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


def _fmt_created(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return "—"
    text = text.replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    if "+" in text:
        text = text.split("+", 1)[0]
    head, dot, tail = text.partition(".")
    if dot and tail[:3].isdigit() and " " not in tail:
        text = head
    text = text.strip()
    if text.endswith("UTC"):
        return text
    return f"{text} UTC"


def _premium_line(db: Database, user_id: int) -> str:
    prem.ensure_trial_expired(db, user_id)
    status = prem.get_status(db, user_id)
    if not status.is_premium:
        return "❌ нет"
    details: list[str] = []
    if status.permanent:
        details.append("бессрочный")
    if status.stars_active:
        suffix = ", отменена автопродление" if status.stars_canceled else ""
        if status.in_stars_grace and status.stars_grace_until > 0:
            details.append(
                f"Stars grace до {_fmt_ts(status.stars_grace_until)}{suffix}"
            )
        else:
            details.append(f"Stars до {_fmt_ts(status.stars_until)}{suffix}")
    if status.trial_active:
        details.append(f"пробный до {_fmt_ts(status.trial_until)}")
    if status.twitch_active:
        details.append("Twitch")
    now = int(time.time())
    feat_parts: list[str] = []
    for fid, until in sorted(
        ((fid, int(until)) for fid, until in status.features.items() if int(until) > now),
        key=lambda item: item[0],
    ):
        canceled = ", отменена" if status.is_feature_canceled(fid) else ""
        feat_parts.append(f"{fid} до {_fmt_ts(until)}{canceled}")
    if feat_parts:
        details.append("функции: " + "; ".join(feat_parts))
    if not details:
        return "✅ активен"
    return "✅ активен — " + "; ".join(details)


async def _user_label(bot, user_id: int) -> str:
    try:
        chat = await bot.get_chat(user_id)
    except Exception:
        return f"<code>{user_id}</code>"
    username = (getattr(chat, "username", "") or "").strip()
    name = (getattr(chat, "full_name", "") or "").strip()
    parts = [f"<code>{user_id}</code>"]
    if username:
        parts.append(f"@{_esc(username)}")
    if name:
        parts.append(f"({_esc(name)})")
    return " ".join(parts)


def _twitch_channel_link(username: object) -> str:
    login = str(username or "").strip().lstrip("@").lower()
    if not login:
        return "—"
    return f"https://www.twitch.tv/{login}"


def _telegram_chat_link(
    chat_id: object,
    *,
    username: str = "",
    thread_id: object = None,
) -> str:
    """Public t.me/@name, private t.me/c/…, or tg://user for DMs."""
    handle = str(username or "").strip().lstrip("@")
    tid: int | None
    try:
        tid = int(thread_id) if thread_id is not None else None
    except (TypeError, ValueError):
        tid = None
    if tid is not None and tid <= 0:
        tid = None
    if handle:
        if tid is not None:
            return f"https://t.me/{handle}/{tid}"
        return f"https://t.me/{handle}"
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return "—"
    if cid == 0:
        return "—"
    if cid > 0:
        return f"tg://user?id={cid}"
    raw = str(cid)
    internal = raw[4:] if raw.startswith("-100") else str(abs(cid))
    if tid is not None:
        return f"https://t.me/c/{internal}/{tid}"
    # /1 opens the chat in clients that require a message id.
    return f"https://t.me/c/{internal}/1"


def _read_only_invite_link(chat, *, username: str) -> str:
    """Primary invite for a *private* chat/channel — never export/create/revoke.

    Public chats already have ``t.me/username``. For private ones Telegram may
    expose the existing primary invite on ``get_chat`` when the bot is admin.
    """
    if username:
        return "—"
    try:
        cid = int(getattr(chat, "id", 0) or 0)
    except (TypeError, ValueError):
        cid = 0
    # Private user DMs have no invite link.
    if cid > 0:
        return "—"
    invite = (getattr(chat, "invite_link", None) or "").strip()
    return invite or "—"


async def _chat_fields(bot, sub: Subscription) -> dict[str, str]:
    """Extra table rows describing the delivery chat/channel.

    Invite links: only ``chat.invite_link`` from getChat. Do **not** call
    export/create/revoke — export rotates the channel primary invite.
    """
    dest = (sub.dest_type or "").strip().lower()
    thread_id = getattr(sub, "thread_id", None)
    if dest in ("discord", "webhook"):
        return {}
    if dest == "max":
        state = "привязан" if int(sub.chat_id or 0) else "не привязан"
        return {"chat_title": state}
    try:
        chat = await bot.get_chat(sub.chat_id)
    except Exception:
        return {
            "chat_title": "недоступен для бота",
            "chat_username": "—",
            "chat_link": _telegram_chat_link(
                sub.chat_id, thread_id=thread_id
            ),
            "invite_link": "—",
        }
    title = (
        getattr(chat, "title", "") or getattr(chat, "full_name", "") or ""
    ).strip()
    username = (getattr(chat, "username", "") or "").strip()
    return {
        "chat_title": title or "—",
        "chat_username": f"@{username}" if username else "—",
        "chat_link": _telegram_chat_link(
            sub.chat_id, username=username, thread_id=thread_id
        ),
        "invite_link": _read_only_invite_link(chat, username=username),
    }


def _render_table(
    rows: list[tuple[str, str]], *, limits: dict[str, int] | None = None
) -> str:
    """Fixed-width two-column table that lines up inside <pre>."""
    per_field = limits or {}
    name_width = max(len(name) for name, _ in rows)
    lines = [f"{'Поле':<{name_width}}  Значение"]
    lines.append(f"{'─' * name_width}  {'─' * 8}")
    for name, raw in rows:
        value = " ".join(str(raw).split())
        limit = per_field.get(
            name, _LINK_VALUE_LIMIT if name in _LINK_FIELDS else _VALUE_LIMIT
        )
        if len(value) > limit:
            value = value[: limit - 1] + "…"
        value = _esc(value)
        lines.append(f"{name:<{name_width}}  {value}")
    return "\n".join(lines)


def _template_value(text: object) -> str:
    """One-line template preview; newlines would break the <pre> alignment."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [" ".join(line.split()) for line in raw.split("\n")]
    return " ↵ ".join(line for line in lines if line) or "—"


async def _format_sub_block(
    bot, sub: Subscription, number: int
) -> str:
    chat_fields = await _chat_fields(bot, sub)
    values = {
        "id": sub.id,
        "owner_id": sub.owner_id,
        "twitch_username": sub.twitch_username,
        "twitch_user_id": sub.twitch_user_id,
        "twitch_link": _twitch_channel_link(sub.twitch_username),
        "dest_type": sub.dest_type,
        "chat_id": sub.chat_id,
        "thread_id": sub.thread_id if sub.thread_id is not None else "NULL",
        "enabled": _flag(sub.enabled),
        "delivery_paused": _flag(getattr(sub, "delivery_paused", False)),
        "disable_notification": _flag(
            getattr(sub, "disable_notification", False)
        ),
        "manual_template": _flag(getattr(sub, "manual_template", False)),
        "message_template": _template_value(sub.message_template),
        "notify_on_live": _flag(sub.notify_on_live),
        "notify_on_end": _flag(sub.notify_on_end),
        "notify_on_category_change": _flag(sub.notify_on_category_change),
        "notify_on_drops": _flag(getattr(sub, "notify_on_drops", False)),
        "delay_minutes": sub.delay_minutes,
        "created_at": _fmt_created(getattr(sub, "created_at", "")),
    }
    rows: list[tuple[str, str]] = []
    for field in _TABLE_FIELDS:
        if field in ("chat_title", "chat_username", "chat_link", "invite_link"):
            if field in chat_fields:
                rows.append((field, chat_fields[field]))
            continue
        rows.append((field, str(values[field])))
    title = f"<b>Подписка #{number}"
    username = (sub.twitch_username or "").strip()
    if username:
        title += f" — {_esc(username)}"
    title += "</b>"
    body = title + "\n<pre>" + _render_table(
        rows,
        limits={
            "message_template": _TEMPLATE_VALUE_LIMIT,
            "chat_link": _LINK_VALUE_LIMIT,
            "twitch_link": _LINK_VALUE_LIMIT,
            "invite_link": _LINK_VALUE_LIMIT,
        },
    ) + "</pre>"
    clickable: list[str] = []
    twitch_url = values["twitch_link"]
    if twitch_url != "—":
        clickable.append(f'<a href="{_esc(twitch_url)}">Twitch</a>')
    invite_url = chat_fields.get("invite_link") or ""
    chat_url = chat_fields.get("chat_link") or ""
    if invite_url and invite_url != "—":
        clickable.append(f'<a href="{_esc(invite_url)}">инвайт</a>')
    elif chat_url and chat_url != "—":
        clickable.append(f'<a href="{_esc(chat_url)}">чат/канал</a>')
    if clickable:
        body += "\n🔗 " + " · ".join(clickable)
    return body


async def _send_chunks(bot, chat_id: int, header: str, blocks: list[str]) -> None:
    chunk = header
    for block in blocks:
        candidate = f"{chunk}\n\n{block}"
        if len(candidate) > _CHUNK_LIMIT and chunk != header:
            await bot.send_message(
                chat_id,
                chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            chunk = block
        else:
            chunk = candidate
    await bot.send_message(
        chat_id,
        chunk,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def _send_lookup_result(
    bot, chat_id: int, db: Database, target_id: int, lang: str
) -> None:
    subs = sorted(db.get_subscriptions_by_owner(target_id), key=lambda s: s.id)
    header = (
        f"👤 Пользователь: {await _user_label(bot, target_id)}\n"
        f"⭐ Premium: {_premium_line(db, target_id)}\n"
        f"📋 Подписок: {len(subs)}"
    )
    blocks = [
        await _format_sub_block(bot, sub, number)
        for number, sub in enumerate(subs, 1)
    ]
    if not blocks:
        blocks = ["Подписок нет."]
    await _send_chunks(bot, chat_id, header, blocks)


def _looks_like_user_id(text: str) -> int | None:
    if not re.fullmatch(r"\d{3,}", text):
        return None
    value = int(text)
    return value if value > 0 else None


def _remember_user_profile(db: Database, user) -> None:
    """Persist @username + display name from a Telegram User object."""
    user_id = int(getattr(user, "id", 0) or 0)
    if not user_id:
        return
    username = (getattr(user, "username", "") or "").strip()
    if username:
        db.remember_username(user_id, username)
    first = (getattr(user, "first_name", "") or "").strip()
    last = (getattr(user, "last_name", "") or "").strip()
    if first or last:
        db.remember_display_name(user_id, first, last)


async def _cache_profile_from_chat(bot, db: Database, user_id: int) -> None:
    """Fill username/name caches for a user the bot can fetch by id."""
    try:
        chat = await bot.get_chat(user_id)
    except Exception:
        return
    cid = int(getattr(chat, "id", user_id))
    username = (getattr(chat, "username", "") or "").strip()
    if username:
        db.remember_username(cid, username)
    first = (getattr(chat, "first_name", "") or "").strip()
    last = (getattr(chat, "last_name", "") or "").strip()
    if first or last:
        db.remember_display_name(cid, first, last)


def _candidate_label(hit: dict) -> str:
    name = " ".join(
        p for p in (hit.get("first_name") or "", hit.get("last_name") or "") if p
    ).strip()
    if not name:
        name = str(hit.get("full_name") or "").strip() or "—"
    handle = (hit.get("username") or "").strip()
    suffix = f" @{handle}" if handle else ""
    return f"{name}{suffix} · {hit['user_id']}"


def _name_candidates_markup(hits: list[dict], lang: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                _candidate_label(hit)[:64],
                callback_data=f"admin_sub:pick:{int(hit['user_id'])}",
            )
        ]
        for hit in hits
    ]
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang),
                callback_data="admin_sub:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _resolve_target(
    bot, db: Database, message
) -> tuple[int | None, list[dict], str]:
    """Resolve Telegram user id from forward / numeric ID / @username / display name.

    Returns ``(user_id, name_hits, name_query)``. ``user_id`` is set on a unique
    resolve; ``name_hits`` is set when the admin must pick among display-name matches.
    """
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        if isinstance(origin, MessageOriginUser):
            sender = origin.sender_user
            _remember_user_profile(db, sender)
            return int(sender.id), [], ""
        if isinstance(origin, MessageOriginHiddenUser):
            query = (getattr(origin, "sender_user_name", "") or "").strip()
            hits = db.find_users_by_display_name(query) if query else []
            if len(hits) == 1:
                return int(hits[0]["user_id"]), [], ""
            return None, hits, query
        return None, [], ""
    text = (message.text or "").strip()
    user_id = _looks_like_user_id(text)
    if user_id is not None:
        await _cache_profile_from_chat(bot, db, user_id)
        return user_id, [], ""
    if not text:
        return None, [], ""

    username = text if text.startswith("@") else None
    if username is None:
        from links import parse_telegram_public_chat_link

        bare = parse_telegram_public_chat_link(text)
        if bare:
            username = f"@{bare}"
    # Bare single token: try @username first, then fall back to display-name search.
    try_name_after_username = False
    if username is None and " " not in text and "/" not in text:
        username = f"@{text}"
        try_name_after_username = True
    if username is not None:
        handle = username.lstrip("@")
        # Bots cannot look up arbitrary private users by username: prefer the cache
        # filled from inbound updates, then fall back to public chats/channels.
        cached = db.get_user_id_by_username(handle)
        if cached is not None:
            return cached, [], ""
        try:
            chat = await bot.get_chat(username)
        except Exception:
            chat = None
        if chat is not None:
            cid = int(chat.id)
            chat_username = (getattr(chat, "username", "") or "").strip()
            if chat_username:
                db.remember_username(cid, chat_username)
            first = (getattr(chat, "first_name", "") or "").strip()
            last = (getattr(chat, "last_name", "") or "").strip()
            if first or last:
                db.remember_display_name(cid, first, last)
            return cid, [], ""
        if not try_name_after_username:
            return None, [], ""

    hits = db.find_users_by_display_name(text)
    if len(hits) == 1:
        return int(hits[0]["user_id"]), [], ""
    return None, hits, text


async def admin_start_subscription_lookup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Admin panel → «Подписка»: ask for the user reference."""
    user_id = update.effective_user.id
    if not _can_use_admin_tools(user_id):
        return
    lang = _user_lang(context, user_id)
    context.user_data[_LOOKUP_FLAG] = True
    await context.bot.send_message(
        reply_chat_id(update),
        t("admin_sub_prompt", lang),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        btn("wizard_cancel", lang),
                        callback_data="admin_sub:cancel",
                    )
                ]
            ]
        ),
    )


async def admin_cancel_subscription_lookup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    context.user_data.pop(_LOOKUP_FLAG, None)
    lang = _user_lang(context, query.from_user.id)
    try:
        await query.edit_message_text(t("cancelled", lang))
    except Exception:
        logger.debug("admin lookup cancel edit failed", exc_info=True)


async def handle_admin_subscription_lookup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Pending «Подписка» prompt: resolve the user and dump premium + subs."""
    if not context.user_data.get(_LOOKUP_FLAG):
        return
    user_id = update.effective_user.id
    if not _can_use_admin_tools(user_id):
        context.user_data.pop(_LOOKUP_FLAG, None)
        return
    lang = _user_lang(context, user_id)
    message = update.effective_message
    if message is None:
        return
    db: Database = context.application.bot_data["db"]
    target_id, name_hits, name_query = await _resolve_target(context.bot, db, message)
    if target_id is not None:
        context.user_data.pop(_LOOKUP_FLAG, None)
        await _send_lookup_result(
            context.bot, reply_chat_id(update), db, target_id, lang
        )
        raise ApplicationHandlerStop
    if name_hits:
        # Keep the prompt armed until the admin picks a candidate or cancels.
        await message.reply_text(
            t("admin_sub_name_matches", lang, query=name_query or "—"),
            reply_markup=_name_candidates_markup(name_hits, lang),
        )
        raise ApplicationHandlerStop
    context.user_data.pop(_LOOKUP_FLAG, None)
    await message.reply_text(t("admin_sub_not_found", lang))
    raise ApplicationHandlerStop


async def admin_pick_subscription_lookup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Inline pick after a multi-match display-name search."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    user_id = query.from_user.id
    if not _can_use_admin_tools(user_id):
        context.user_data.pop(_LOOKUP_FLAG, None)
        await query.answer()
        return
    await query.answer()
    context.user_data.pop(_LOOKUP_FLAG, None)
    lang = _user_lang(context, user_id)
    try:
        target_id = int(query.data.rsplit(":", 1)[-1])
    except ValueError:
        return
    if target_id <= 0:
        return
    db: Database = context.application.bot_data["db"]
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        logger.debug("admin lookup pick clear markup failed", exc_info=True)
    await _send_lookup_result(
        context.bot, reply_chat_id(update), db, target_id, lang
    )
