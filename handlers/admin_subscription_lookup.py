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
from dataclasses import fields as dataclass_fields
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
_PAGE_SIZE = 5
# Phone Telegram <pre> ~48 monospace cells; keep name+value on one visual line.
_PRE_LINE_WIDTH = 48
_NAME_WIDTH_CAP = 20
_VALUE_LIMIT = 48
_LONG_VALUE_LIMIT = 120
_LINK_VALUE_LIMIT = 60

_CHAT_FIELDS = ("chat_title", "chat_username", "chat_link", "invite_link")
# Computed rows inserted right after the stored field they describe.
_EXTRA_AFTER = {
    "twitch_user_id": ("stream_link",),
    "chat_id": _CHAT_FIELDS,
}
# Every stored setting (dataclass order) plus the computed rows.
_TABLE_FIELDS = tuple(
    name
    for field_name in (f.name for f in dataclass_fields(Subscription))
    for name in (field_name, *_EXTRA_AFTER.get(field_name, ()))
)

_LINK_FIELDS = frozenset({"chat_link", "stream_link", "invite_link"})
_PLATFORM_LINK_LABELS = {
    "twitch": "Twitch",
    "twitch_team": "Twitch team",
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "vkplay": "VK Play",
    "goodgame": "GoodGame",
    "kick": "Kick",
}
_LONG_FIELDS = frozenset(
    {
        "message_template",
        "top_donations_template",
        "schedule_cancel_template",
        "custom_buttons",
        "multistream_channels",
        "category_filter",
        "category_watch_prefs",
        "release_watch_prefs",
        "giveaway_watch_prefs",
        "ignore_keywords",
    }
)
_FIELD_LIMITS = {
    **{name: _LONG_VALUE_LIMIT for name in _LONG_FIELDS},
    **{name: _LINK_VALUE_LIMIT for name in _LINK_FIELDS},
}
_SECRET_FIELDS = frozenset({"discord_webhook", "webhook_url", "webhook_secret"})

def _esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def _esc_attr(value: object) -> str:
    """Escape for HTML attribute values (Telegram <a href="…">)."""
    return html.escape(str(value), quote=True)


def _html_link(url: object, label: str) -> str | None:
    """Build a Telegram HTML <a> or None if href is empty/placeholder."""
    href = str(url or "").strip()
    if not href or href == "—":
        return None
    return f'<a href="{_esc_attr(href)}">{_esc(label)}</a>'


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


def _stream_platform_key(sub: Subscription) -> str:
    """Resolve platform from stream_platform and/or ext:* twitch_user_id."""
    import stream_platforms as sp

    parsed = sp.parse_external_user_id(
        str(getattr(sub, "twitch_user_id", "") or "")
    )
    if parsed:
        return parsed[0]
    plat = str(getattr(sub, "stream_platform", "") or "").strip().lower()
    if plat:
        return plat
    return "twitch"


def _stream_channel_link(sub: Subscription) -> tuple[str, str]:
    """Return (url, platform_label) for the streamer page — not always Twitch."""
    import stream_platforms as sp

    plat = _stream_platform_key(sub)
    label = _PLATFORM_LINK_LABELS.get(plat, plat or "Twitch")
    stored = str(getattr(sub, "stream_url", "") or "").strip()
    if stored:
        return stored, label

    if sp.is_external_subscription(
        stream_platform=plat,
        twitch_user_id=str(getattr(sub, "twitch_user_id", "") or ""),
    ):
        ch = sp.channel_from_subscription(
            stream_platform=plat,
            twitch_username=str(getattr(sub, "twitch_username", "") or ""),
            twitch_user_id=str(getattr(sub, "twitch_user_id", "") or ""),
            stream_url="",
        )
        if ch is not None and str(ch.url or "").strip():
            return str(ch.url).strip(), label
        return "—", label

    login = str(getattr(sub, "twitch_username", "") or "").strip().lstrip("@")
    if not login:
        return "—", label
    if plat == "twitch_team":
        from twitch import TwitchClient

        return TwitchClient.team_page_url(login), label
    return f"https://www.twitch.tv/{login.lower()}", label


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
    if dest == "vk":
        group_id = int(sub.chat_id or 0)
        state = f"сообщество {group_id}" if group_id else "не привязано"
        fields = {"chat_title": state}
        if group_id > 0:
            fields["chat_link"] = f"https://vk.com/club{group_id}"
        return fields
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


def _clip_label(name: str, width: int) -> str:
    if len(name) <= width:
        return name
    if width <= 1:
        return name[:width]
    # Keep head+tail so sibling long names stay distinct in the narrow column.
    if width >= 8:
        head = (width - 1) // 2
        tail = width - 1 - head
        return f"{name[:head]}…{name[-tail:]}"
    return name[: width - 1] + "…"


def _value_chunks(value: str, width: int) -> list[str]:
    if width < 1:
        width = 1
    if not value:
        return ["—"]
    return [value[i : i + width] for i in range(0, len(value), width)]


def _render_table(
    rows: list[tuple[str, str]], *, limits: dict[str, int] | None = None
) -> str:
    """Fixed-width two-column table that lines up inside <pre>.

    Name column is capped so long dataclass field names do not push the
    value onto the next visual line on phone Telegram clients.
    """
    per_field = limits or {}
    raw_max = max((len(name) for name, _ in rows), default=len("Поле"))
    name_width = min(max(raw_max, len("Поле")), _NAME_WIDTH_CAP)
    value_width = max(8, _PRE_LINE_WIDTH - name_width - 2)
    lines = [f"{'Поле':<{name_width}}  Значение"]
    lines.append(f"{'─' * name_width}  {'─' * 8}")
    for name, raw in rows:
        label = _clip_label(name, name_width)
        value = " ".join(str(raw).split())
        limit = per_field.get(
            name, _LINK_VALUE_LIMIT if name in _LINK_FIELDS else _VALUE_LIMIT
        )
        if len(value) > limit:
            value = value[: limit - 1] + "…"
        value = _esc(value)
        chunks = _value_chunks(value, value_width)
        lines.append(f"{label:<{name_width}}  {chunks[0]}")
        pad = " " * name_width
        for extra in chunks[1:]:
            lines.append(f"{pad}  {extra}")
    return "\n".join(lines)


def _template_value(text: object) -> str:
    """One-line template preview; newlines would break the <pre> alignment."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [" ".join(line.split()) for line in raw.split("\n")]
    return " ↵ ".join(line for line in lines if line) or "—"


def _plain_value(value: object) -> str:
    if isinstance(value, bool):
        return _flag(value)
    if value is None:
        return "—"
    text = str(value).strip()
    return text or "—"


def _button_style_value(raw: object) -> str:
    return str(raw or "").strip() or "default"


def _image_position_value(raw: object) -> str:
    pos = str(raw or "").strip()
    if pos == "before":
        return "в начале"
    if pos == "after":
        return "в конце"
    return "—"


def _custom_buttons_value(raw: object) -> str:
    from custom_buttons import parse_custom_buttons

    buttons = parse_custom_buttons(str(raw or ""))
    if not buttons:
        return "нет"
    parts = [f"{i}. {b['text']} → {b['url']}" for i, b in enumerate(buttons, 1)]
    return f"{len(buttons)}: " + " | ".join(parts)


def _multistream_value(raw: object) -> str:
    from multistream import parse_multistream_channels

    channels = parse_multistream_channels(str(raw or ""))
    if not channels:
        return "нет"
    labels = ", ".join(f"{c.platform}:{c.channel_id}" for c in channels)
    return f"{len(channels)}: {labels}"


def _category_filter_value(raw: object) -> str:
    from db import parse_category_filter

    cats = parse_category_filter(str(raw or ""))
    if not cats:
        return "нет"
    return ", ".join(c["name"] for c in cats)


def _category_watch_value(raw: object) -> str:
    from db import category_watch_is_digest, parse_category_watch_prefs

    prefs = parse_category_watch_prefs(str(raw or ""))
    if prefs is None:
        return "нет"
    max_viewers = "∞" if prefs.max_viewers is None else str(prefs.max_viewers)
    parts = [
        "категории: " + (", ".join(c["name"] for c in prefs.categories) or "—"),
        f"зрители: {prefs.min_viewers}–{max_viewers}",
    ]
    if prefs.language:
        parts.append(f"язык: {prefs.language}")
    if prefs.tags:
        parts.append("теги: " + ", ".join(prefs.tags))
    parts.append("18+: " + ("скрыто" if prefs.exclude_mature else "показано"))
    parts.append("дайджест" if category_watch_is_digest(prefs) else "онлайн")
    return "; ".join(parts)


def _release_watch_value(raw: object) -> str:
    from db import parse_release_watch_prefs

    prefs = parse_release_watch_prefs(str(raw or ""))
    if prefs is None:
        return "нет"
    platforms = ", ".join(p.platform_name for p in prefs.platforms) or "—"
    return (
        f"{prefs.game_name}; платформы: {platforms}; "
        f"за {prefs.days_before} дн."
    )


def _giveaway_watch_value(raw: object) -> str:
    from db import parse_giveaway_watch_prefs

    prefs = parse_giveaway_watch_prefs(str(raw or ""))
    if prefs is None:
        return "нет"
    platforms = ", ".join(p.platform_name for p in prefs.platforms) or "—"
    cut = (
        "любая скидка"
        if prefs.deal_cut_min is None
        else f"скидка от {prefs.deal_cut_min}%"
    )
    return f"{prefs.game_name}; платформы: {platforms}; {cut}"


_VALUE_FORMATTERS = {
    "message_template": _template_value,
    "top_donations_template": _template_value,
    "schedule_cancel_template": _template_value,
    "custom_buttons": _custom_buttons_value,
    "multistream_channels": _multistream_value,
    "category_filter": _category_filter_value,
    "category_watch_prefs": _category_watch_value,
    "release_watch_prefs": _release_watch_value,
    "giveaway_watch_prefs": _giveaway_watch_value,
    "button_style": _button_style_value,
    "image_position": _image_position_value,
    "created_at": _fmt_created,
}


async def _format_sub_block(
    bot, sub: Subscription, number: int
) -> str:
    chat_fields = await _chat_fields(bot, sub)
    stream_url, stream_label = _stream_channel_link(sub)
    values = {
        "stream_link": stream_url,
        "thread_id": sub.thread_id if sub.thread_id is not None else "NULL",
    }
    for item in dataclass_fields(sub):
        name = item.name
        if name in values:
            continue
        raw = getattr(sub, name, None)
        if name in _SECRET_FIELDS:
            values[name] = "задан" if str(raw or "").strip() else "—"
            continue
        formatter = _VALUE_FORMATTERS.get(name)
        values[name] = formatter(raw) if formatter else _plain_value(raw)
    rows: list[tuple[str, str]] = []
    for field in _TABLE_FIELDS:
        if field in _CHAT_FIELDS:
            value = chat_fields.get(field)
            if value and value.strip() != "—":
                rows.append((field, value))
            continue
        value = str(values[field])
        # Hide unfilled fields; booleans still show as true/false.
        if value.strip() in ("—", "NULL", "[]"):
            continue
        rows.append((field, value))
    title = f"<b>Подписка #{number}"
    username = (sub.twitch_username or "").strip()
    if username:
        title += f" — {_esc(username)}"
    plat = _stream_platform_key(sub)
    if plat and plat != "twitch":
        title += f" · {_esc(_PLATFORM_LINK_LABELS.get(plat, plat))}"
    title += "</b>"
    body = (
        title
        + "\n<pre>"
        + _render_table(rows, limits=_FIELD_LIMITS)
        + "</pre>"
    )
    clickable: list[str] = []
    stream_a = _html_link(stream_url, stream_label)
    if stream_a:
        clickable.append(stream_a)
    invite_a = _html_link(chat_fields.get("invite_link"), "инвайт")
    chat_a = _html_link(chat_fields.get("chat_link"), "чат/канал")
    if invite_a:
        clickable.append(invite_a)
    elif chat_a:
        clickable.append(chat_a)
    if clickable:
        body += "\n🔗 " + " · ".join(clickable)
    return body


def _more_markup(target_id: int, next_offset: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("admin_sub_more", lang),
                    callback_data=f"admin_sub:more:{int(target_id)}:{int(next_offset)}",
                )
            ]
        ]
    )


async def _send_chunks(
    bot,
    chat_id: int,
    header: str,
    blocks: list[str],
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    chunk = header
    for block in blocks:
        candidate = f"{chunk}\n\n{block}" if chunk else block
        if len(candidate) > _CHUNK_LIMIT and chunk:
            await bot.send_message(
                chat_id,
                chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            chunk = block
        else:
            chunk = candidate
    if not chunk:
        return
    await bot.send_message(
        chat_id,
        chunk,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )


async def _send_lookup_result(
    bot,
    chat_id: int,
    db: Database,
    target_id: int,
    lang: str,
    *,
    offset: int = 0,
) -> None:
    subs = sorted(db.get_subscriptions_by_owner(target_id), key=lambda s: s.id)
    total = len(subs)
    start = max(0, int(offset))
    page = subs[start : start + _PAGE_SIZE]
    next_offset = start + len(page)
    has_more = next_offset < total
    markup = _more_markup(target_id, next_offset, lang) if has_more else None

    if start == 0:
        header = (
            f"👤 Пользователь: {await _user_label(bot, target_id)}\n"
            f"⭐ Premium: {_premium_line(db, target_id)}\n"
            f"📋 Подписок: {total}"
        )
        if not page:
            await _send_chunks(bot, chat_id, header, ["Подписок нет."])
            return
        blocks = [
            await _format_sub_block(bot, sub, number)
            for number, sub in enumerate(page, start + 1)
        ]
        await _send_chunks(bot, chat_id, header, blocks, reply_markup=markup)
        return

    if not page:
        return
    blocks = [
        await _format_sub_block(bot, sub, number)
        for number, sub in enumerate(page, start + 1)
    ]
    # Continuation pages: no premium header, just the next subscription blocks.
    await _send_chunks(bot, chat_id, "", blocks, reply_markup=markup)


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
        disable_web_page_preview=True,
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
    # Keep the flag so a follow-up username/ID/forward retries the search.
    await message.reply_text(
        t("admin_sub_not_found", lang),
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
        disable_web_page_preview=True,
    )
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


async def admin_more_subscription_lookup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """«Загрузить ещё»: next page of five subscriptions for the same user."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    user_id = query.from_user.id
    if not _can_use_admin_tools(user_id):
        await query.answer()
        return
    await query.answer()
    lang = _user_lang(context, user_id)
    parts = query.data.split(":")
    # admin_sub:more:{target_id}:{offset}
    try:
        target_id = int(parts[2])
        offset = int(parts[3])
    except (IndexError, ValueError):
        return
    if target_id <= 0 or offset < 0:
        return
    db: Database = context.application.bot_data["db"]
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        logger.debug("admin lookup more clear markup failed", exc_info=True)
    await _send_lookup_result(
        context.bot,
        reply_chat_id(update),
        db,
        target_id,
        lang,
        offset=offset,
    )
