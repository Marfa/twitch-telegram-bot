"""FACEIT match alerts (A) + championship digest (C)."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes, ConversationHandler

import analytics
import beta as beta_features
import faceit as faceit_api
import premium as prem
from bot_helpers import reply_chat_id
from config import MAX_SUBSCRIPTIONS_PER_OWNER
from db import Database, Subscription, is_faceit_match_sub
from i18n import DEFAULT_LOCALE, t

logger = logging.getLogger(__name__)

FACEIT_BETA_ID = "faceit-matches"
_DIGEST_MIN_INTERVAL_SEC = 50 * 60
_READY_STATUSES = frozenset(
    {"ready", "ongoing", "LIVE", "live", "configuring", "READY", "ONGOING"}
)
_FINISHED_STATUSES = frozenset(
    {"finished", "FINISHED", "aborted", "cancelled", "CANCELLED"}
)


def faceit_feature_available(db: Database, user_id: int) -> bool:
    from config import FACEIT_FEATURE_ENABLED

    if not FACEIT_FEATURE_ENABLED:
        return False
    return beta_features.is_enabled(db, user_id, FACEIT_BETA_ID)


def _user_lang(db: Database, user_id: int) -> str:
    return db.get_user_locale(user_id) or DEFAULT_LOCALE


async def faceit_entitled(bot: Any, db: Database, user_id: int) -> bool:
    return await prem.has_feature(bot, db, user_id, "alert_types")


def faceit_hub_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("faceit_hub_streamer", lang),
                    callback_data="fc:streamer",
                )
            ],
            [
                InlineKeyboardButton(
                    t("faceit_hub_digest", lang),
                    callback_data="fc:digest",
                )
            ],
            [
                InlineKeyboardButton(
                    t("faceit_hub_back", lang),
                    callback_data="fc:close",
                )
            ],
        ]
    )


def faceit_events_keyboard(
    lang: str, *, ready: bool, finished: bool
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ("✅ " if ready else "⬜️ ") + t("faceit_event_ready", lang),
                    callback_data="fc:ev:ready",
                )
            ],
            [
                InlineKeyboardButton(
                    ("✅ " if finished else "⬜️ ")
                    + t("faceit_event_finished", lang),
                    callback_data="fc:ev:finished",
                )
            ],
            [
                InlineKeyboardButton(
                    t("faceit_events_continue", lang),
                    callback_data="fc:ev:done",
                )
            ],
        ]
    )


def faceit_digest_keyboard(lang: str, *, digest_enabled: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t("faceit_digest_browse", lang),
                callback_data="fc:digest:browse",
            )
        ],
    ]
    if digest_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    t("faceit_digest_disable", lang),
                    callback_data="fc:digest:off",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    t("faceit_digest_enable", lang),
                    callback_data="fc:digest:on",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("faceit_hub_back", lang),
                callback_data="fc:hub",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def faceit_game_keyboard(lang: str, prefix: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                g.upper(),
                callback_data=f"{prefix}:{g}",
            )
        ]
        for g in faceit_api.SUPPORTED_GAMES
    ]
    rows.append(
        [
            InlineKeyboardButton(
                t("faceit_hub_back", lang),
                callback_data="fc:hub",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def open_faceit_hub(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    db: Database = context.application.bot_data["db"]
    user_id = (query.from_user.id if query else update.effective_user.id)  # type: ignore[union-attr]
    lang = _user_lang(db, user_id)
    if not faceit_feature_available(db, user_id):
        text = t("faceit_beta_required", lang)
        if query:
            await query.edit_message_text(text)
        else:
            await context.bot.send_message(reply_chat_id(update), text)
        return ConversationHandler.END
    text = t("faceit_hub_prompt", lang)
    markup = faceit_hub_keyboard(lang)
    if query:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except Exception:
            await context.bot.send_message(
                reply_chat_id(update), text, reply_markup=markup
            )
    else:
        await context.bot.send_message(
            reply_chat_id(update), text, reply_markup=markup
        )
    return ConversationHandler.END


async def start_faceit_streamer_wizard(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Conversation entry: Матчи FACEIT → Оповещения по стримеру."""
    from bot import FACEIT_NICKNAME

    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()
    db: Database = context.application.bot_data["db"]
    user_id = query.from_user.id
    lang = _user_lang(db, user_id)
    if not faceit_feature_available(db, user_id):
        await query.edit_message_text(t("faceit_beta_required", lang))
        return ConversationHandler.END
    if not await faceit_entitled(context.bot, db, user_id):
        await query.edit_message_text(t("faceit_need_premium", lang))
        return ConversationHandler.END
    if not faceit_api.api_configured():
        await query.edit_message_text(t("faceit_api_unconfigured", lang))
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["alert_type"] = "faceit_match"
    context.user_data["faceit_game"] = faceit_api.DEFAULT_GAME
    context.user_data["notify_faceit_match_ready"] = True
    context.user_data["notify_faceit_match_finished"] = True
    await query.edit_message_text(
        t(
            "faceit_nickname_prompt",
            lang,
            game=context.user_data["faceit_game"].upper(),
        ),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t(
                            "faceit_change_game",
                            lang,
                            game=context.user_data["faceit_game"].upper(),
                        ),
                        callback_data="fc:game:pick",
                    )
                ]
            ]
        ),
    )
    return FACEIT_NICKNAME


async def on_faceit_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int | None:
    """Hub / digest callbacks outside the streamer wizard."""
    query = update.callback_query
    if not query or not query.data:
        return None
    data = query.data
    if data == "fc:streamer":
        return None
    await query.answer()
    db: Database = context.application.bot_data["db"]
    user_id = query.from_user.id
    lang = _user_lang(db, user_id)
    if not faceit_feature_available(db, user_id):
        await query.edit_message_text(t("faceit_beta_required", lang))
        return ConversationHandler.END

    if data == "fc:close":
        try:
            await query.edit_message_text(t("faceit_hub_closed", lang))
        except Exception:
            pass
        return ConversationHandler.END

    if data in ("fc:hub", "fc:digest:back"):
        await query.edit_message_text(
            t("faceit_hub_prompt", lang),
            reply_markup=faceit_hub_keyboard(lang),
        )
        return ConversationHandler.END

    if data == "fc:streamer":
        # Handled as ConversationHandler entry (start_faceit_streamer_wizard).
        return None

    if data == "fc:digest":
        prefs = db.get_faceit_prefs(user_id)
        enabled = bool(prefs and prefs.digest_enabled)
        game = (prefs.game if prefs else faceit_api.DEFAULT_GAME).upper()
        await query.edit_message_text(
            t("faceit_digest_prompt", lang, game=game),
            reply_markup=faceit_digest_keyboard(lang, digest_enabled=enabled),
        )
        return ConversationHandler.END

    if data == "fc:digest:on":
        if not await faceit_entitled(context.bot, db, user_id):
            await query.edit_message_text(t("faceit_need_premium", lang))
            return ConversationHandler.END
        if not faceit_api.api_configured():
            await query.edit_message_text(t("faceit_api_unconfigured", lang))
            return ConversationHandler.END
        prefs = db.upsert_faceit_prefs(user_id, digest_enabled=True)
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)
        await query.edit_message_text(
            t("faceit_digest_enabled", lang, game=(prefs.game or "cs2").upper()),
            reply_markup=faceit_digest_keyboard(lang, digest_enabled=True),
        )
        analytics.capture(user_id, "faceit_digest_enabled", {"game": prefs.game})
        return ConversationHandler.END

    if data == "fc:digest:off":
        db.upsert_faceit_prefs(user_id, digest_enabled=False)
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)
        await query.edit_message_text(
            t("faceit_digest_disabled", lang),
            reply_markup=faceit_digest_keyboard(lang, digest_enabled=False),
        )
        return ConversationHandler.END

    if data == "fc:digest:browse":
        prefs = db.get_faceit_prefs(user_id)
        game = prefs.game if prefs else faceit_api.DEFAULT_GAME
        await _send_championship_browse(context.bot, user_id, lang, game)
        return ConversationHandler.END

    if data == "fc:game:pick":
        await query.edit_message_text(
            t("faceit_pick_game", lang),
            reply_markup=faceit_game_keyboard(lang, "fc:game:set"),
        )
        if context.user_data.get("alert_type") == "faceit_match":
            from bot import FACEIT_NICKNAME

            return FACEIT_NICKNAME
        return ConversationHandler.END

    if data.startswith("fc:game:set:"):
        game = data.rsplit(":", 1)[-1]
        if game not in faceit_api.SUPPORTED_GAMES:
            game = faceit_api.DEFAULT_GAME
        context.user_data["faceit_game"] = game
        from bot import FACEIT_NICKNAME

        if context.user_data.get("alert_type") == "faceit_match":
            await query.edit_message_text(
                t("faceit_nickname_prompt", lang, game=game.upper()),
            )
            return FACEIT_NICKNAME
        db.upsert_faceit_prefs(user_id, game=game)
        prefs = db.get_faceit_prefs(user_id)
        await query.edit_message_text(
            t("faceit_digest_prompt", lang, game=game.upper()),
            reply_markup=faceit_digest_keyboard(
                lang, digest_enabled=bool(prefs and prefs.digest_enabled)
            ),
        )
        return ConversationHandler.END

    return None

async def receive_faceit_nickname(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from bot import FACEIT_EVENTS, FACEIT_NICKNAME

    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id  # type: ignore[union-attr]
    lang = _user_lang(db, user_id)
    text = (update.effective_message.text or "").strip() if update.effective_message else ""
    if not text:
        await update.effective_message.reply_text(  # type: ignore[union-attr]
            t("faceit_nickname_prompt", lang, game=str(context.user_data.get("faceit_game") or "cs2").upper())
        )
        return FACEIT_NICKNAME
    game = str(context.user_data.get("faceit_game") or faceit_api.DEFAULT_GAME)
    try:
        player = await asyncio.to_thread(
            faceit_api.get_player, nickname=text, game=game
        )
    except faceit_api.FaceitError:
        logger.exception("FACEIT lookup failed nick=%s", text)
        await update.effective_message.reply_text(t("faceit_lookup_failed", lang))  # type: ignore[union-attr]
        return FACEIT_NICKNAME
    if not player:
        await update.effective_message.reply_text(t("faceit_player_not_found", lang))  # type: ignore[union-attr]
        return FACEIT_NICKNAME
    pid = str(player.get("player_id") or "")
    nick = str(player.get("nickname") or text)
    elo, level = faceit_api.player_skill(player, game)
    context.user_data["faceit_player_id"] = pid
    context.user_data["faceit_nickname"] = nick
    context.user_data["twitch_user_id"] = f"faceit:{pid}"
    context.user_data["twitch_username"] = nick
    context.user_data["notify_on_live"] = False
    context.user_data["notify_on_end"] = False
    context.user_data["notify_on_category_change"] = False
    context.user_data.setdefault("notify_faceit_match_ready", True)
    context.user_data.setdefault("notify_faceit_match_finished", True)
    await update.effective_message.reply_text(  # type: ignore[union-attr]
        t(
            "faceit_player_found",
            lang,
            nickname=html.escape(nick),
            level=html.escape(level),
            elo=html.escape(elo),
            game=game.upper(),
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    await update.effective_message.reply_text(  # type: ignore[union-attr]
        t("faceit_events_prompt", lang),
        reply_markup=faceit_events_keyboard(
            lang,
            ready=bool(context.user_data.get("notify_faceit_match_ready")),
            finished=bool(context.user_data.get("notify_faceit_match_finished")),
        ),
    )
    return FACEIT_EVENTS


async def receive_faceit_events_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from bot import FACEIT_EVENTS
    from handlers.wizard import _go_template_prompt

    query = update.callback_query
    if not query or not query.data:
        return FACEIT_EVENTS
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, query.from_user.id)
    data = query.data
    if data == "fc:ev:ready":
        context.user_data["notify_faceit_match_ready"] = not bool(
            context.user_data.get("notify_faceit_match_ready")
        )
    elif data == "fc:ev:finished":
        context.user_data["notify_faceit_match_finished"] = not bool(
            context.user_data.get("notify_faceit_match_finished")
        )
    elif data == "fc:ev:done":
        ready = bool(context.user_data.get("notify_faceit_match_ready"))
        finished = bool(context.user_data.get("notify_faceit_match_finished"))
        if not ready and not finished:
            await query.answer(t("faceit_events_need_one", lang), show_alert=True)
            return FACEIT_EVENTS
        context.user_data["message_template"] = t(
            "faceit_default_template",
            lang,
            nickname=context.user_data.get("faceit_nickname") or "",
        )
        await query.answer()
        try:
            await query.edit_message_text("✓")
        except Exception:
            pass
        return await _go_template_prompt(update, context, lang)

    await query.answer()
    await query.edit_message_reply_markup(
        reply_markup=faceit_events_keyboard(
            lang,
            ready=bool(context.user_data.get("notify_faceit_match_ready")),
            finished=bool(context.user_data.get("notify_faceit_match_finished")),
        )
    )
    return FACEIT_EVENTS


def _parse_seen(raw: str) -> dict[str, str]:
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return {}
    matches = data.get("matches") if isinstance(data, dict) else None
    if not isinstance(matches, dict):
        return {}
    return {str(k): str(v) for k, v in matches.items()}


def _dump_seen(matches: dict[str, str]) -> str:
    # Keep last ~40 match ids
    items = list(matches.items())[-40:]
    return json.dumps({"matches": dict(items)}, ensure_ascii=False)


async def _send_championship_browse(
    bot: Any, user_id: int, lang: str, game: str
) -> None:
    try:
        upcoming = await asyncio.to_thread(
            faceit_api.list_championships, game, kind="upcoming", limit=5
        )
        ongoing = await asyncio.to_thread(
            faceit_api.list_championships, game, kind="ongoing", limit=5
        )
    except faceit_api.FaceitError:
        await bot.send_message(user_id, t("faceit_lookup_failed", lang))
        return
    lines = [t("faceit_browse_header", lang, game=game.upper())]
    for label, items in (
        (t("faceit_browse_ongoing", lang), ongoing),
        (t("faceit_browse_upcoming", lang), upcoming),
    ):
        lines.append(f"\n<b>{html.escape(label)}</b>")
        if not items:
            lines.append(t("faceit_browse_empty", lang))
            continue
        for ch in items[:5]:
            name = html.escape(str(ch.get("name") or ch.get("id") or "—"))
            cid = str(ch.get("id") or "")
            url = html.escape(faceit_api.championship_url(cid), quote=True)
            status = html.escape(str(ch.get("status") or "—"))
            lines.append(f'• <a href="{url}">{name}</a> — {status}')
    lines.append("\n" + t("faceit_attribution", lang))
    await bot.send_message(
        user_id,
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def _deliver_faceit_text(
    bot: Any,
    db: Database,
    sub: Subscription,
    text: str,
    *,
    topic_key: str = "faceit_match",
) -> bool:
    dest = (sub.dest_type or "dm").strip().lower()
    chat_id = int(sub.chat_id or sub.owner_id)
    thread_id = None
    try:
        if dest == "dm":
            from dm_topics import resolve_alert_thread_id

            thread_id = await resolve_alert_thread_id(bot, db, sub, topic_key)
            chat_id = sub.owner_id
        await bot.send_message(
            chat_id,
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=bool(sub.disable_link_preview),
            disable_notification=bool(getattr(sub, "disable_notification", False)),
            message_thread_id=thread_id,
        )
        return True
    except Exception:
        logger.exception(
            "FACEIT deliver failed sub=%s dest=%s", sub.id, dest
        )
        return False



async def go_faceit_twitch_link_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    """Optional FACEIT nickname step for Twitch subscriptions (path B)."""
    from bot import FACEIT_TWITCH_LINK

    context.user_data.setdefault("faceit_game", faceit_api.DEFAULT_GAME)
    chat_id = reply_chat_id(update)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t("faceit_twitch_skip", lang),
                callback_data="fc:twitch:skip",
            )
        ],
        [
            InlineKeyboardButton(
                t(
                    "faceit_change_game",
                    lang,
                    game=str(context.user_data.get("faceit_game") or "cs2").upper(),
                ),
                callback_data="fc:twitch:game:pick",
            )
        ],
    ]
    if context.user_data.get("wizard_edit") and (
        context.user_data.get("faceit_player_id")
        or context.user_data.get("edit_faceit_had_link")
    ):
        rows.insert(
            1,
            [
                InlineKeyboardButton(
                    t("faceit_twitch_clear", lang),
                    callback_data="fc:twitch:clear",
                )
            ],
        )
    markup = InlineKeyboardMarkup(rows)
    text = t(
        "faceit_twitch_link_prompt",
        lang,
        game=str(context.user_data.get("faceit_game") or "cs2").upper(),
    )
    if update.callback_query and not context.user_data.get("wizard_edit"):
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    elif update.effective_message and not (
        update.callback_query and context.user_data.get("wizard_edit")
    ):
        await update.effective_message.reply_text(text, reply_markup=markup)
    else:
        await context.bot.send_message(chat_id, text, reply_markup=markup)
    return FACEIT_TWITCH_LINK


async def _reshow_edit_after_faceit(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> int:
    from bot import _edit_menu_text, _edit_options_for_sub, _owner_sub_number

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id  # type: ignore[union-attr]
    sub_id = int(context.user_data.get("edit_sub_id") or 0)
    sub = db.get_subscription(sub_id, owner_id) if sub_id else None
    if not sub:
        await context.bot.send_message(reply_chat_id(update), t("sub_not_found", lang))
        return ConversationHandler.END
    show_adv = await prem.advanced_mode_on(
        context.bot, db, owner_id, channel=sub.twitch_username
    )
    await context.bot.send_message(
        reply_chat_id(update),
        _edit_menu_text(
            lang,
            sub_id=_owner_sub_number(db, owner_id, sub_id),
            username=sub.twitch_username,
            show_advanced=show_adv,
        ),
        reply_markup=_edit_options_for_sub(sub, lang, show_advanced=show_adv, db=db),
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def start_edit_faceit(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Edit path B: FACEIT nickname on an existing Twitch subscription."""
    query = update.callback_query
    if not query or not query.data:
        return ConversationHandler.END
    await query.answer()
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    if is_faceit_match_sub(sub):
        return ConversationHandler.END
    if not faceit_feature_available(db, query.from_user.id):
        await query.edit_message_text(t("faceit_beta_required", lang))
        return ConversationHandler.END
    if not faceit_api.api_configured():
        await query.edit_message_text(t("faceit_api_unconfigured", lang))
        return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["faceit_game"] = (
        str(sub.faceit_game or "").strip() or faceit_api.DEFAULT_GAME
    )
    if sub.faceit_player_id:
        context.user_data["faceit_player_id"] = sub.faceit_player_id
        context.user_data["faceit_nickname"] = sub.faceit_nickname or ""
        context.user_data["edit_faceit_had_link"] = True
    else:
        context.user_data.pop("faceit_player_id", None)
        context.user_data.pop("faceit_nickname", None)
        context.user_data.pop("edit_faceit_had_link", None)
    try:
        await query.edit_message_text("✓")
    except Exception:
        pass
    return await go_faceit_twitch_link_prompt(update, context, lang)


async def receive_faceit_twitch_link(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.wizard import _go_template_prompt

    db: Database = context.application.bot_data["db"]
    user_id = update.effective_user.id  # type: ignore[union-attr]
    lang = _user_lang(db, user_id)
    editing = bool(context.user_data.get("wizard_edit") and context.user_data.get("edit_sub_id"))
    text = (update.effective_message.text or "").strip() if update.effective_message else ""
    if not text:
        return await go_faceit_twitch_link_prompt(update, context, lang)
    game = str(context.user_data.get("faceit_game") or faceit_api.DEFAULT_GAME)
    if not faceit_api.api_configured():
        await update.effective_message.reply_text(t("faceit_api_unconfigured", lang))  # type: ignore[union-attr]
        if editing:
            return await _reshow_edit_after_faceit(update, context, lang)
        return await _go_template_prompt(update, context, lang)
    try:
        player = await asyncio.to_thread(
            faceit_api.get_player, nickname=text, game=game
        )
    except faceit_api.FaceitError:
        await update.effective_message.reply_text(t("faceit_lookup_failed", lang))  # type: ignore[union-attr]
        return await go_faceit_twitch_link_prompt(update, context, lang)
    if not player:
        await update.effective_message.reply_text(t("faceit_player_not_found", lang))  # type: ignore[union-attr]
        return await go_faceit_twitch_link_prompt(update, context, lang)
    pid = str(player.get("player_id") or "")
    nick = str(player.get("nickname") or text)
    elo, level = faceit_api.player_skill(player, game)
    context.user_data["faceit_player_id"] = pid
    context.user_data["faceit_nickname"] = nick
    context.user_data["faceit_game"] = game
    # Do not enable match alerts on Twitch live sub
    context.user_data["notify_faceit_match_ready"] = False
    context.user_data["notify_faceit_match_finished"] = False
    await update.effective_message.reply_text(  # type: ignore[union-attr]
        t(
            "faceit_player_found",
            lang,
            nickname=html.escape(nick),
            level=html.escape(str(level)),
            elo=html.escape(str(elo)),
            game=game.upper(),
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    if editing:
        sub_id = int(context.user_data["edit_sub_id"])
        db.update_subscription(
            sub_id,
            user_id,
            faceit_player_id=pid,
            faceit_nickname=nick,
            faceit_game=game,
            notify_faceit_match_ready=False,
            notify_faceit_match_finished=False,
        )
        await update.effective_message.reply_text(t("faceit_link_saved", lang))  # type: ignore[union-attr]
        return await _reshow_edit_after_faceit(update, context, lang)
    return await _go_template_prompt(update, context, lang)


async def receive_faceit_twitch_link_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from bot import FACEIT_TWITCH_LINK
    from handlers.wizard import _go_template_prompt

    query = update.callback_query
    if not query or not query.data:
        return FACEIT_TWITCH_LINK
    await query.answer()
    db: Database = context.application.bot_data["db"]
    lang = _user_lang(db, query.from_user.id)
    data = query.data
    editing = bool(context.user_data.get("wizard_edit") and context.user_data.get("edit_sub_id"))
    if data == "fc:twitch:clear":
        context.user_data.pop("faceit_player_id", None)
        context.user_data.pop("faceit_nickname", None)
        context.user_data["notify_faceit_match_ready"] = False
        context.user_data["notify_faceit_match_finished"] = False
        if editing:
            db.update_subscription(
                int(context.user_data["edit_sub_id"]),
                query.from_user.id,
                faceit_player_id="",
                faceit_nickname="",
                faceit_game="",
                notify_faceit_match_ready=False,
                notify_faceit_match_finished=False,
            )
            try:
                await query.edit_message_text(t("faceit_link_cleared", lang))
            except Exception:
                pass
            return await _reshow_edit_after_faceit(update, context, lang)
        try:
            await query.edit_message_text("✓")
        except Exception:
            pass
        return await go_faceit_twitch_link_prompt(update, context, lang)
    if data == "fc:twitch:skip":
        if not editing:
            context.user_data.pop("faceit_player_id", None)
            context.user_data.pop("faceit_nickname", None)
            context.user_data["notify_faceit_match_ready"] = False
            context.user_data["notify_faceit_match_finished"] = False
        try:
            await query.edit_message_text("✓")
        except Exception:
            pass
        if editing:
            return await _reshow_edit_after_faceit(update, context, lang)
        return await _go_template_prompt(update, context, lang)
    if data == "fc:twitch:game:pick":
        await query.edit_message_text(
            t("faceit_pick_game", lang),
            reply_markup=faceit_game_keyboard(lang, "fc:twitch:game:set"),
        )
        return FACEIT_TWITCH_LINK
    if data.startswith("fc:twitch:game:set:"):
        game = data.rsplit(":", 1)[-1]
        if game not in faceit_api.SUPPORTED_GAMES:
            game = faceit_api.DEFAULT_GAME
        context.user_data["faceit_game"] = game
        return await go_faceit_twitch_link_prompt(update, context, lang)
    return FACEIT_TWITCH_LINK


async def check_faceit_matches(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Poll match transitions + championship digest."""
    from config import FACEIT_FEATURE_ENABLED

    if not FACEIT_FEATURE_ENABLED:
        return
    db: Database = context.application.bot_data["db"]
    bot = context.bot
    if not faceit_api.api_configured():
        return
    await _check_faceit_player_matches(bot, db)
    await _check_faceit_digest(bot, db)


async def _check_faceit_player_matches(bot: Any, db: Database) -> None:
    subs = db.get_enabled_faceit_match_subscriptions()
    if not subs:
        return
    # Deduplicate players
    by_player: dict[tuple[str, str], list[Subscription]] = {}
    for sub in subs:
        key = (
            (sub.faceit_player_id or "").strip(),
            (sub.faceit_game or faceit_api.DEFAULT_GAME).strip().lower()
            or faceit_api.DEFAULT_GAME,
        )
        if not key[0]:
            continue
        by_player.setdefault(key, []).append(sub)

    for (player_id, game), group in by_player.items():
        try:
            matches = await asyncio.to_thread(
                faceit_api.player_matches, player_id, game, limit=10
            )
        except faceit_api.FaceitError:
            logger.exception("FACEIT matches poll failed player=%s", player_id)
            continue
        for sub in group:
            lang = _user_lang(db, sub.owner_id)
            seen = _parse_seen(getattr(sub, "faceit_match_seen", "") or "")
            primed = bool(seen)
            new_seen = dict(seen)
            elo, level, nick = await asyncio.to_thread(
                faceit_api.get_player_stats_cached, player_id, game
            )
            nick = nick if nick != "—" else (sub.faceit_nickname or sub.twitch_username)
            for match in matches:
                mid = faceit_api.match_id_of(match)
                if not mid:
                    continue
                status = faceit_api.match_status(match)
                prev = seen.get(mid)
                new_seen[mid] = status or prev or ""
                if not primed:
                    continue
                event: str | None = None
                if (
                    sub.notify_faceit_match_ready
                    and status in _READY_STATUSES
                    and (prev is None or prev not in _READY_STATUSES)
                ):
                    event = "ready"
                elif (
                    sub.notify_faceit_match_finished
                    and status in _FINISHED_STATUSES
                    and (prev is None or prev not in _FINISHED_STATUSES)
                ):
                    event = "finished"
                if not event:
                    continue
                url = faceit_api.match_url(mid, game)
                body = t(
                    "faceit_match_alert_ready"
                    if event == "ready"
                    else "faceit_match_alert_finished",
                    lang,
                    nickname=html.escape(nick),
                    elo=html.escape(elo),
                    level=html.escape(level),
                    game=html.escape(game.upper()),
                    match_id=html.escape(mid),
                    match_status=html.escape(status or event),
                    faceit_url=html.escape(url, quote=True),
                )
                # Optional user template override with placeholders
                tpl = (sub.message_template or "").strip()
                if tpl and ("{" in tpl):
                    from twitch import render_template

                    rendered = render_template(
                        tpl,
                        {
                            "username": nick,
                            "url": url,
                            "game": game.upper(),
                            "name": nick,
                            "id": mid,
                            "type": event,
                        },
                        extra={
                            "faceit_nickname": nick,
                            "faceit_elo": elo,
                            "faceit_level": level,
                            "faceit_url": url,
                            "match_id": mid,
                            "match_status": status or event,
                        },
                    )
                    body = html.escape(rendered) if "<" not in rendered else rendered
                body = body + "\n\n" + t("faceit_attribution", lang)
                ok = await _deliver_faceit_text(bot, db, sub, body)
                if ok:
                    analytics.capture(
                        sub.owner_id,
                        "faceit_match_alert",
                        {
                            "subscription_id": sub.id,
                            "event": event,
                            "match_id": mid,
                            "game": game,
                        },
                    )
            if new_seen != seen:
                db.update_subscription(
                    sub.id,
                    sub.owner_id,
                    faceit_match_seen=_dump_seen(new_seen),
                    mark_sync_edited=False,
                )


async def _check_faceit_digest(bot: Any, db: Database) -> None:
    owners = db.list_faceit_digest_owner_ids()
    if not owners:
        return
    now = int(time.time())
    for owner_id in owners:
        prefs = db.get_faceit_prefs(owner_id)
        if not prefs or not prefs.digest_enabled:
            continue
        if prefs.last_digest_at and now - int(prefs.last_digest_at) < _DIGEST_MIN_INTERVAL_SEC:
            continue
        lang = _user_lang(db, owner_id)
        game = prefs.game or faceit_api.DEFAULT_GAME
        try:
            upcoming = await asyncio.to_thread(
                faceit_api.list_championships, game, kind="upcoming", limit=10
            )
            ongoing = await asyncio.to_thread(
                faceit_api.list_championships, game, kind="ongoing", limit=10
            )
        except faceit_api.FaceitError:
            logger.exception("FACEIT digest fetch failed owner=%s", owner_id)
            continue
        notified = set(prefs.notified_ids or [])
        fresh: list[dict[str, Any]] = []
        for ch in ongoing + upcoming:
            cid = str(ch.get("id") or "")
            if not cid or cid in notified:
                continue
            fresh.append(ch)
            notified.add(cid)
        if not fresh and prefs.last_digest_at:
            db.upsert_faceit_prefs(owner_id, last_digest_at=now)
            continue
        lines = [t("faceit_digest_header", lang, game=game.upper())]
        if not fresh:
            lines.append(t("faceit_browse_empty", lang))
        for ch in fresh[:8]:
            name = html.escape(str(ch.get("name") or "—"))
            cid = str(ch.get("id") or "")
            url = html.escape(faceit_api.championship_url(cid), quote=True)
            status = html.escape(str(ch.get("status") or "—"))
            lines.append(f'• <a href="{url}">{name}</a> — {status}')
        lines.append("\n" + t("faceit_attribution", lang))
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("faceit_digest_disable", lang),
                        callback_data="fc:digest:off",
                    )
                ]
            ]
        )
        try:
            from dm_topics import resolve_user_topic_thread

            thread_id = await resolve_user_topic_thread(
                bot, db, owner_id, "faceit_match"
            )
            await bot.send_message(
                owner_id,
                "\n".join(lines),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=markup,
                message_thread_id=thread_id,
            )
        except Exception:
            logger.exception("FACEIT digest send failed owner=%s", owner_id)
            continue
        # Cap notified list
        notified_list = list(notified)[-80:]
        db.upsert_faceit_prefs(
            owner_id,
            notified_ids=notified_list,
            last_digest_at=now,
        )
        analytics.capture(
            owner_id,
            "faceit_digest_sent",
            {"game": game, "count": len(fresh)},
        )

