"""Guest Star collab alerts — own-channel EventSub + delivery to subscription dests."""
from __future__ import annotations

import html
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application
from telegram.constants import ParseMode

from db import Database, Subscription
from i18n import DEFAULT_LOCALE, t
from twitch import GUEST_STAR_SCOPE, TwitchClient

logger = logging.getLogger(__name__)


def _log_collab_eventsub_failed(exc_type: str) -> None:
    logger.warning("collab EventSub enable failed: %s", exc_type)


def collab_oauth_ready() -> bool:
    from config import twitch_eventsub_callback_url, twitch_oauth_redirect_uri

    return bool(twitch_oauth_redirect_uri() and twitch_eventsub_callback_url())


def enable_collab_eventsub(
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
    uid = str(twitch_user_id)
    sub_id = twitch.create_guest_star_eventsub(
        broadcaster_id=uid,
        moderator_id=uid,
        callback=callback,
        secret=eventsub_secret(),
    )
    db.upsert_collab_alert(
        owner_id,
        enabled=True,
        twitch_user_id=uid,
        twitch_login=twitch_login,
        refresh_token=refresh,
        eventsub_id=sub_id,
    )
    return sub_id


async def maybe_prompt_collab_oauth(
    bot: Any,
    db: Database,
    twitch: TwitchClient,
    user_id: int,
    lang: str,
) -> bool:
    """Send OAuth prompt if Guest Star scope is missing. True if prompt sent."""
    from bot_helpers import with_oauth_legal
    from config import twitch_oauth_redirect_uri
    from health import create_pending_login_state

    row = db.get_collab_alert(user_id)
    if row and row.enabled and row.eventsub_id and row.refresh_token:
        try:
            token_data = twitch.refresh_user_token(row.refresh_token)
            access = token_data.get("access_token") or ""
            refresh = token_data.get("refresh_token") or row.refresh_token
            if access and twitch.token_has_scope(access, GUEST_STAR_SCOPE):
                if refresh != row.refresh_token:
                    db.upsert_collab_alert(
                        user_id,
                        enabled=True,
                        twitch_user_id=row.twitch_user_id,
                        twitch_login=row.twitch_login,
                        refresh_token=refresh,
                        eventsub_id=row.eventsub_id,
                    )
                return False
        except Exception:
            pass
    # Try any fan-out store with a refresh token.
    refresh = ""
    if row and row.refresh_token:
        refresh = row.refresh_token
    else:
        sync = db.get_twitch_sync(user_id)
        if sync and sync.refresh_token:
            refresh = sync.refresh_token
    if refresh:
        try:
            token_data = twitch.refresh_user_token(refresh)
            access = token_data.get("access_token") or ""
            new_refresh = token_data.get("refresh_token") or refresh
            if access and twitch.token_has_scope(access, GUEST_STAR_SCOPE):
                info = twitch.validate_user_token(access) or {}
                twitch_user_id = str(info.get("user_id") or "")
                twitch_login = str(info.get("login") or "")
                if twitch_user_id:
                    enable_collab_eventsub(
                        db,
                        twitch,
                        user_id,
                        refresh=new_refresh,
                        twitch_user_id=twitch_user_id,
                        twitch_login=twitch_login,
                    )
                    return False
        except Exception as exc:
            _log_collab_eventsub_failed(type(exc).__name__)

    if not collab_oauth_ready():
        await bot.send_message(user_id, t("collab_oauth_unavailable", lang))
        return True
    redirect = twitch_oauth_redirect_uri()
    state = create_pending_login_state(user_id, lang, purpose="collab")
    url = twitch.build_authorize_url(
        redirect_uri=redirect, state=state, force_verify=True
    )
    await bot.send_message(
        user_id,
        with_oauth_legal(t("collab_oauth_prompt", lang), lang),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("collab_oauth_button", lang), url=url
                    )
                ]
            ]
        ),
    )
    return True


async def complete_collab_oauth(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    from i18n import other_menu_inline
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    db: Database = application.bot_data["db"]
    twitch: TwitchClient = application.bot_data["twitch"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    if error:
        key = "oauth_denied" if error == "access_denied" else "collab_oauth_failed"
        await application.bot.send_message(
            owner_id,
            t(key, lang),
            reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
        )
        return
    info = token_info or {}
    if not info.get("access_token") or not info.get("twitch_user_id"):
        await application.bot.send_message(
            owner_id,
            t("collab_oauth_failed", lang),
            reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
        )
        return
    access = info.get("access_token") or ""
    if not twitch.token_has_scope(access, GUEST_STAR_SCOPE):
        await application.bot.send_message(
            owner_id,
            t("collab_oauth_failed", lang),
            reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
        )
        return
    refresh = info.get("refresh_token") or ""
    twitch_user_id = info.get("twitch_user_id") or ""
    twitch_login = info.get("twitch_login") or ""
    apply_oauth_success_tokens(db, owner_id, info)
    await restore_after_twitch_oauth(application, owner_id)
    try:
        enable_collab_eventsub(
            db,
            twitch,
            owner_id,
            refresh=refresh,
            twitch_user_id=twitch_user_id,
            twitch_login=twitch_login,
        )
    except Exception as exc:
        _log_collab_eventsub_failed(type(exc).__name__)
        await application.bot.send_message(
            owner_id,
            t("collab_oauth_failed", lang),
            reply_markup=other_menu_inline(lang, user_id=owner_id, db=db),
        )
        return
    ud = application.user_data[owner_id]
    await_template = bool(ud.pop("collab_template_after_oauth", None))
    await application.bot.send_message(
        owner_id,
        t(
            "collab_oauth_done",
            lang,
            login=html.escape(twitch_login or "—"),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=(
            None
            if await_template
            else other_menu_inline(lang, user_id=owner_id, db=db)
        ),
    )
    if await_template:
        await _send_pending_collab_template_prompt(
            application, owner_id, lang, ud
        )


async def _send_pending_collab_template_prompt(
    application: Application,
    owner_id: int,
    lang: str,
    ud: dict[str, Any],
) -> None:
    """After OAuth: ask for collab template (wizard or edit)."""
    from bot_helpers import _wizard
    from i18n import placeholders_link_html

    edit_sub_id = ud.get("edit_sub_id")
    if edit_sub_id:
        from bot import _owner_sub_number

        db: Database = application.bot_data["db"]
        sub_num = _owner_sub_number(db, owner_id, int(edit_sub_id))
        await application.bot.send_message(
            owner_id,
            t(
                "edit_collab_prompt",
                lang,
                sub_id=sub_num,
                current=t("edit_collab_current_off", lang),
                placeholders_link=placeholders_link_html(lang),
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=_wizard(lang, back=False),
        )
        return
    await application.bot.send_message(
        owner_id,
        t(
            "collab_template_prompt",
            lang,
            placeholders_link=placeholders_link_html(lang),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=_wizard(lang, back=True),
    )


def ensure_collab_for_subscription(
    db: Database,
    twitch: TwitchClient,
    sub: Subscription,
) -> str:
    """Enable EventSub when sub wants collab and OAuth login matches. Error key or ''."""
    if not getattr(sub, "notify_on_collab", False):
        return ""
    if not collab_oauth_ready():
        return "collab_oauth_unavailable"
    row = db.get_collab_alert(sub.owner_id)
    if not row or not row.refresh_token:
        return "collab_needs_oauth"
    try:
        token_data = twitch.refresh_user_token(row.refresh_token)
        access = token_data.get("access_token") or ""
        refresh = token_data.get("refresh_token") or row.refresh_token
        if not access or not twitch.token_has_scope(access, GUEST_STAR_SCOPE):
            return "collab_needs_oauth"
        info = twitch.validate_user_token(access) or {}
        login = str(info.get("login") or row.twitch_login or "").strip().lower()
        uid = str(info.get("user_id") or row.twitch_user_id or "")
        sub_login = (sub.twitch_username or "").strip().lower()
        if not login or not sub_login or login != sub_login:
            return "collab_login_mismatch"
        if not uid:
            return "collab_oauth_failed"
        enable_collab_eventsub(
            db,
            twitch,
            sub.owner_id,
            refresh=refresh,
            twitch_user_id=uid,
            twitch_login=login,
        )
    except Exception as exc:
        _log_collab_eventsub_failed(type(exc).__name__)
        return "collab_oauth_failed"
    return ""


async def _try_edit_collab_previous(
    bot: Any,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    lang: str,
    bot_username: str = "",
) -> bool:
    """Edit live alert message in place. True if edited (or unchanged)."""
    dest = str(getattr(sub, "dest_type", "") or "")
    if dest not in ("dm", "chat", "channel", "group"):
        return False
    mid = getattr(sub, "last_message_id", None)
    chat_id = getattr(sub, "chat_id", None)
    if mid is None or chat_id in (None, 0):
        return False
    from handlers.delivery import _alert_chat_button_markup
    from twitch import template_uses_html

    markup = _alert_chat_button_markup(
        sub, lang, db=db, bot_username=bot_username
    )
    from rich_template import template_uses_rich_markdown

    collab_tmpl = str(getattr(sub, "collab_message_template", "") or "")
    if template_uses_rich_markdown(text) or template_uses_rich_markdown(collab_tmpl):
        from rich_message import edit_rich_message

        if await edit_rich_message(
            bot,
            chat_id=int(chat_id),
            message_id=int(mid),
            rich_message={"markdown": text},
            reply_markup=markup,
        ):
            return True
    parse_mode = (
        ParseMode.HTML if template_uses_html(collab_tmpl) else None
    )
    kwargs = {
        "chat_id": int(chat_id),
        "message_id": int(mid),
        "reply_markup": markup,
    }
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    try:
        await bot.edit_message_text(text, **kwargs)
        return True
    except BadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err:
            return True
        if any(
            token in err
            for token in (
                "there is no text",
                "message can't be edited",
                "message to edit has no text",
                "no text in the message",
            )
        ):
            try:
                await bot.edit_message_caption(
                    caption=text, **kwargs
                )
                return True
            except BadRequest as cap_exc:
                cap_err = str(cap_exc).lower()
                if "message is not modified" in cap_err:
                    return True
                logger.warning(
                    "collab edit caption failed sub=%s mid=%s: %s",
                    sub.id,
                    mid,
                    cap_exc,
                )
                return False
        if any(
            token in err
            for token in (
                "message to edit not found",
                "message not found",
                "message identifier is not specified",
                "message can't be edited",
            )
        ):
            logger.warning(
                "collab edit previous missing sub=%s mid=%s: %s",
                sub.id,
                mid,
                exc,
            )
            return False
        logger.warning(
            "collab edit previous failed sub=%s mid=%s: %s",
            sub.id,
            mid,
            exc,
        )
        return False
    except Forbidden:
        raise


async def notify_collab_guest_live(application: Application, event: Any) -> None:
    import asyncio

    from eventsub import collab_template_extra
    from handlers.delivery import _send_notification
    from handlers.wizard import _render_sub_template
    import premium as prem

    if str(getattr(event, "state", "") or "").lower() != "live":
        return
    host_id = str(getattr(event, "host_user_id", "") or "")
    guest_id = str(getattr(event, "guest_user_id", "") or "")
    session_id = str(getattr(event, "session_id", "") or "")
    if not host_id or not guest_id:
        return
    # Ignore host's own slot updates.
    if guest_id == host_id:
        return
    slot = str(getattr(event, "slot_id", "") or "")
    if slot == "0":
        return

    db: Database = application.bot_data["db"]
    twitch: TwitchClient = application.bot_data["twitch"]

    if session_id and not db.claim_collab_guest_seen(session_id, guest_id):
        return

    subs = db.list_collab_subscriptions_for_host(host_id)
    if not subs:
        return

    host_login = str(getattr(event, "host_user_login", "") or "")
    guest_login = str(getattr(event, "guest_user_login", "") or "")
    guest_name = str(getattr(event, "guest_user_name", "") or guest_login)
    guest_extra = collab_template_extra(
        guest_login=guest_login, guest_name=guest_name
    )

    stream: dict[str, Any] | None = None
    try:
        live = await asyncio.to_thread(twitch.get_live_streams, [host_id])
        if isinstance(live, dict):
            stream = live.get(host_id) or next(iter(live.values()), None)
    except Exception:
        logger.exception("Twitch poll failed for collab host %s", host_id)

    bot_username = ""
    try:
        me = application.bot_data.get("bot_username") or ""
        bot_username = str(me or "")
    except Exception:
        bot_username = ""

    for sub in subs:
        if db.is_bot_blocked(sub.owner_id):
            continue
        from bot_helpers import _user_notifications_paused

        if _user_notifications_paused(db, sub.owner_id):
            continue
        delivery_sub = prem.subscription_for_delivery(db, sub)
        if not getattr(delivery_sub, "notify_on_collab", False):
            continue
        collab_tpl = str(
            getattr(delivery_sub, "collab_message_template", "") or ""
        ).strip()
        if not collab_tpl:
            continue
        lang = db.get_user_locale(sub.owner_id) or DEFAULT_LOCALE
        username = (
            str((stream or {}).get("user_login") or "")
            or host_login
            or sub.twitch_username
            or ""
        )
        game = str((stream or {}).get("game_name") or "")
        title = str((stream or {}).get("title") or "")
        from dataclasses import replace

        try:
            render_sub = replace(delivery_sub, message_template=collab_tpl)
        except TypeError:
            render_sub = delivery_sub
            render_sub.message_template = collab_tpl  # type: ignore[attr-defined]
        text = _render_sub_template(
            render_sub,
            username,
            game,
            title,
            twitch=twitch,
            stream=stream,
            extra=guest_extra,
            lang=lang,
        )
        try:
            edited = False
            if getattr(delivery_sub, "collab_edit_previous", False):
                edited = await _try_edit_collab_previous(
                    application.bot,
                    db,
                    delivery_sub,
                    text,
                    lang=lang,
                    bot_username=bot_username,
                )
                if not edited:
                    logger.warning(
                        "collab edit previous fallback to send sub=%s",
                        delivery_sub.id,
                    )
            if not edited:
                await _send_notification(
                    application.bot,
                    db,
                    delivery_sub,
                    text,
                    alert_type="collab",
                    stream=stream,
                    stream_id=session_id
                    or str((stream or {}).get("id") or ""),
                    twitch=twitch,
                    bot_data=application.bot_data,
                )
        except Forbidden:
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, sub.owner_id, source="collab")
        except BadRequest as exc:
            logger.warning(
                "Cannot send collab alert sub=%s: %s", sub.id, exc
            )


async def on_collab_eventsub_revoked(
    application: Application, twitch_user_id: str
) -> None:
    db: Database = application.bot_data["db"]
    owner_ids = db.disable_collab_alerts_for_twitch_user(twitch_user_id)
    for owner_id in owner_ids:
        if db.is_bot_blocked(owner_id):
            continue
        from bot_helpers import _user_notifications_paused

        if _user_notifications_paused(db, owner_id):
            continue
        lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
        try:
            await application.bot.send_message(
                owner_id, t("collab_eventsub_revoked", lang)
            )
        except Forbidden:
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, owner_id, source="collab_revoke")
        except BadRequest as exc:
            logger.warning(
                "Cannot send collab revoke notice to %s: %s", owner_id, exc
            )
