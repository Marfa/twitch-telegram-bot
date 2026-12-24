"""«Ручной шаблон»: ask the owner for the alert text before the stream starts.

When a subscription has the checkbox on, the bot DMs the owner once before the
stream-start alert (or the schedule reminder, when that fires first). The reply
stays the alert text for the whole stream: preview refresh, repeats, and later
alerts of the same stream reuse it and do not ask again. The setup "send test
alert" button still asks every time and does not replace the stream text.
"""
from __future__ import annotations

import html
import logging

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import ApplicationHandlerStop, ContextTypes

from bot_helpers import _user_lang, message_text_for_template
from db import Database, Subscription
from i18n import (
    DEFAULT_LOCALE,
    all_wizard_nav_buttons,
    is_menu_button,
    placeholders_link_html,
    t,
)
from twitch import render_template, template_uses_html

logger = logging.getLogger(__name__)

# Alert kinds that stream subscriptions can use with a hand-written template.
# ``schedule`` is the pre-stream reminder; it is the ask that happens before start.
MANUAL_ALERT_TYPES = frozenset({"live", "end", "category", "upcoming", "schedule"})


def manual_alert_applies(sub: Subscription, alert_type: str | None) -> bool:
    key = (alert_type or "live").strip().lower() or "live"
    return bool(getattr(sub, "manual_template", False)) and key in MANUAL_ALERT_TYPES


def active_manual_template(sub: Subscription, stream_id: str = "") -> str:
    """Hand-written template that is still active for this stream, else ``""``."""
    if not bool(getattr(sub, "manual_template", False)):
        return ""
    text = str(getattr(sub, "manual_alert_text", "") or "")
    if not text.strip():
        return ""
    saved = str(getattr(sub, "manual_alert_stream_id", "") or "").strip()
    sid = str(stream_id or "").strip()
    if saved and sid and saved != sid:
        return ""
    return text


def bind_manual_alert_stream(db: Database, sub: Subscription, stream_id: str) -> None:
    """Attach a pre-stream manual template to the stream that just started."""
    sid = str(stream_id or "").strip()
    if not sid or not active_manual_template(sub, ""):
        return
    if str(getattr(sub, "manual_alert_stream_id", "") or "").strip():
        return
    db.save_manual_alert_text(
        sub.id,
        sub.owner_id,
        str(getattr(sub, "manual_alert_text", "") or ""),
        sid,
    )


def manual_alert_should_ask(
    sub: Subscription,
    alert_type: str | None,
    *,
    is_repeat: bool = False,
) -> bool:
    """Ask only before the stream starts, or once for category/end-only alerts."""
    if is_repeat or not manual_alert_applies(sub, alert_type):
        return False
    key = (alert_type or "live").strip().lower() or "live"
    if key in ("live", "upcoming", "schedule"):
        return True
    # Category / end ask here only when this subscription has no start alert.
    if bool(getattr(sub, "notify_on_live", False)):
        return False
    if int(getattr(sub, "schedule_reminder_minutes", 0) or 0) > 0:
        return False
    return key in ("category", "end")


async def request_manual_alert_text(
    bot,
    db: Database,
    sub: Subscription,
    alert_type: str | None,
    *,
    is_test: bool = False,
    force: bool = False,
    event_key: str = "",
) -> bool:
    """Store the pending alert and DM the owner asking for the template."""
    created = db.save_manual_alert_request(
        sub.owner_id,
        sub.id,
        alert_type or "live",
        is_test,
        event_key=str(event_key or ""),
    )
    if not created and not force:
        # The owner already has this prompt unanswered — do not spam every tick.
        return False
    lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
    try:
        await bot.send_message(
            sub.owner_id,
            t(
                "manual_template_ask_test" if is_test else "manual_template_ask",
                lang,
                sub_id=sub.id,
                twitch_username=html.escape(str(sub.twitch_username or "")),
                placeholders_link=placeholders_link_html(lang),
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning(
            "Cannot ask %s for a manual alert template: %s", sub.owner_id, exc
        )
        return False
    return True


async def receive_manual_alert_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Answer to the «пришлите текст оповещения» prompt: deliver the alert."""
    if update.effective_user is None or update.effective_message is None:
        return
    chat = update.effective_chat
    if chat is not None and chat.type != ChatType.PRIVATE:
        return
    db: Database = context.application.bot_data["db"]
    owner_id = int(update.effective_user.id)
    pending = db.get_manual_alert_request(owner_id)
    if not pending:
        return
    message = update.effective_message
    text = (message.text or message.caption or "").strip()
    if not text or is_menu_button(text) or text in all_wizard_nav_buttons():
        # Menu navigation and empty captions keep their usual handlers.
        return

    lang = _user_lang(context, owner_id)
    sub = db.get_subscription(int(pending["sub_id"]), owner_id)
    if sub is None:
        db.clear_manual_alert_request(owner_id)
        raise ApplicationHandlerStop

    template = message_text_for_template(message)
    alert_kind = str(pending.get("alert_type") or "live")
    if not pending.get("is_test"):
        db.save_manual_alert_text(
            sub.id,
            owner_id,
            template,
            str(pending.get("event_key") or ""),
        )
    if alert_kind == "end" and bool(getattr(sub, "end_stream_stats", False)):
        from end_stream_stats import with_end_stream_stats

        template = with_end_stream_stats(
            template,
            lang,
            getattr(sub, "stream_platform", None),
        )
    photo = getattr(message, "photo", None)
    image_file_id = photo[-1].file_id if photo else None

    from handlers.delivery import (
        _send_notification,
        resolve_setup_test_stream,
        setup_test_alert_type,
    )

    twitch = context.application.bot_data.get("twitch")
    stream = await resolve_setup_test_stream(twitch, sub) if twitch is not None else None
    username = str(
        (stream or {}).get("user_login")
        or (stream or {}).get("user_name")
        or sub.twitch_username
        or ""
    )
    extra = {
        "url": str((stream or {}).get("url") or getattr(sub, "stream_url", "") or "")
    }
    html_on = template_uses_html(template)
    rendered = render_template(
        template,
        username,
        str((stream or {}).get("game_name") or "—"),
        str((stream or {}).get("title") or "—"),
        stream=stream,
        extra=extra,
        strip_name_mentions=bool(getattr(sub, "strip_name_mentions", False)),
        escape_html=html_on,
    )
    db.clear_manual_alert_request(owner_id)
    ok = await _send_notification(
        context.bot,
        db,
        sub,
        rendered,
        alert_type=setup_test_alert_type(sub)
        if pending.get("is_test")
        else str(pending.get("alert_type") or "live"),
        stream=stream,
        stream_id=str((stream or {}).get("id") or ""),
        twitch=twitch,
        bot_data=context.application.bot_data,
        job_queue=context.application.job_queue,
        test_send=bool(pending.get("is_test")),
        manual_resume=True,
        manual_image_file_id=image_file_id,
        # Explicit plain mode: None would fall back to the stored subscription template.
        parse_mode=ParseMode.HTML if html_on else "",
    )
    try:
        await context.bot.send_message(
            owner_id,
            t("manual_template_ask_sent" if ok else "manual_template_ask_failed", lang),
        )
    except (BadRequest, Forbidden) as exc:
        logger.warning("Cannot confirm manual alert to %s: %s", owner_id, exc)
    raise ApplicationHandlerStop
