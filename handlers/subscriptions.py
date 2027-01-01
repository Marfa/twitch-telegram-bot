from __future__ import annotations

import asyncio
import html
import logging
import secrets
from datetime import datetime, timedelta, timezone

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, ContextTypes, ConversationHandler

import analytics
import beta as beta_features
import demo_mode
import premium as prem
import request_context
from bot_helpers import (
    _edit_step_nav,
    _inline_btn_label,
    _menu,
    _pause_notifications_enabled,
    _pulse_reply_keyboard,
    _pulse_wizard_keyboard,
    _settings_inline,
    _settings_kb,
    _user_lang,
    _user_notifications_paused,
    _wizard,
    reply_chat_id,
    retire_setup_card,
    send_reply_keyboard_menu,
    with_oauth_legal,
)
from db import (
    CATEGORY_FILTER_MAX,
    CATEGORY_WATCH_DELIVERY_DIGEST,
    CATEGORY_WATCH_DELIVERY_REALTIME,
    Database,
    Subscription,
    TwitchSync,
    category_watch_is_digest,
    dump_category_filter,
    has_category_filter,
    is_category_watch_sub,
    is_drops_sub,
    is_giveaway_watch_sub,
    is_release_watch_sub,
    parse_category_filter,
)
from db.models import (
    CATEGORY_PICK_PAGE_SIZE,
    CATEGORY_SEARCH_LIMIT,
    WatchPrefs,
    _subscription_cart_snapshot,
    alert_type_from_payload,
    dump_category_watch_prefs,
    migrate_sub_fields_for_alert_type,
    parse_category_watch_prefs,
    subscription_from_cart_snapshot,
)
from handlers.delivery import _resolve_chat_display_name
from handlers.monitoring import _is_unchanged_message_edit
from handlers.settings import complete_chat_oauth, complete_whisper_oauth
from handlers.channel_stats import complete_channel_stats_oauth
from handlers.follow_monitor import complete_follow_monitor_oauth
from handlers.ai_clips import complete_ai_clips_oauth
from handlers.stream_schedule import _complete_schedule_publish
from i18n import (
    DEFAULT_LOCALE,
    SCHEDULE_TZ,
    all_wizard_nav_buttons,
    btn,
    category_filter_nav_keyboard,
    category_filter_pick_keyboard,
    dest_keyboard,
    dest_label,
    edit_game_options_keyboard,
    edit_updated_keyboard,
    ignore_keywords_keyboard,
    import_mode_keyboard,
    is_menu_button,
    subscriptions_menu_inline,
    sync_settings_keyboard,
    sync_unfollow_keyboard,
    delete_all_confirm_keyboard,
    t,
    t_bullet,
    watch_lang_keyboard,
    watch_tags_keyboard,
    watch_viewers_keyboard,
    welcome_demo_keyboard,
    welcome_demo_offer_keyboard,
)
from request_progress import request_progress
from twitch import (
    TwitchClient,
    is_ai_game_cover_image,
    is_game_cover_image,
    is_stream_preview_image,
    is_stream_video_preview_image,
    is_stream_file_video_preview_image,
    merge_ignore_keywords,
    normalize_ignore_keywords,
    normalize_watch_tags,
    template_has_link,
)

logger = logging.getLogger(__name__)

_SUBS_LIST_PAGE_LIMIT = 4000
_PICK_PAGE_SIZE = 8
_SHARE_BETA_ID = "share-alerts"


def _sub_states() -> dict[str, int]:
    from bot import (
        DEST_TYPE,
        EDIT_CATEGORY_FILTER,
        EDIT_CUSTOM_BUTTONS,
        EDIT_IGNORE_KEYWORDS,
        EDIT_MULTISTREAM,
        EDIT_REPEAT,
        EDIT_OVERLAP,
        EDIT_REPEATS,
        EDIT_TEMPLATE,
        PAUSE_ALERTS_DAYS,
        SYNC_DAYS,
    )

    return {
        "DEST_TYPE": DEST_TYPE,
        "EDIT_CATEGORY_FILTER": EDIT_CATEGORY_FILTER,
        "EDIT_CUSTOM_BUTTONS": EDIT_CUSTOM_BUTTONS,
        "EDIT_IGNORE_KEYWORDS": EDIT_IGNORE_KEYWORDS,
        "EDIT_MULTISTREAM": EDIT_MULTISTREAM,
        "EDIT_OVERLAP": EDIT_OVERLAP,
        "EDIT_REPEAT": EDIT_REPEAT,
        "EDIT_REPEATS": EDIT_REPEATS,
        "EDIT_TEMPLATE": EDIT_TEMPLATE,
        "PAUSE_ALERTS_DAYS": PAUSE_ALERTS_DAYS,
        "SYNC_DAYS": SYNC_DAYS,
    }


def _edit_menu_text(*args, **kwargs):
    from bot import _edit_menu_text as _impl

    return _impl(*args, **kwargs)


def _edit_options_for_sub(*args, **kwargs):
    from bot import _edit_options_for_sub as _impl

    return _impl(*args, **kwargs)


async def _prompt_edit_template(*args, **kwargs):
    from bot import _prompt_edit_template as _impl

    return await _impl(*args, **kwargs)


def _ignore_keywords_current_label(*args, **kwargs):
    from bot import _ignore_keywords_current_label as _impl

    return _impl(*args, **kwargs)


def _repeat_current_label(*args, **kwargs):
    from bot import _repeat_current_label as _impl

    return _impl(*args, **kwargs)


def _set_wizard_back(*args, **kwargs):
    from handlers.wizard import _set_wizard_back as _impl

    return _impl(*args, **kwargs)


async def _show_premium_gate(*args, **kwargs):
    from handlers.wizard import _show_premium_gate as _impl

    return await _impl(*args, **kwargs)

_PENDING_IMPORT_TTL_SEC = 1800
_SYNC_PERIOD_MIN = 1
_SYNC_PERIOD_MAX = 365
_PAUSE_DAYS_MAX = 365


def _owner_sub_numbers(db: Database, owner_id: int) -> dict[int, int]:
    """1-based owner list index per subscription id (one owner query)."""
    return {sub.id: i for i, sub in enumerate(_subs_for_owner(db, owner_id), 1)}


def _owner_sub_number(db: Database, owner_id: int, sub_id: int) -> int:
    return _owner_sub_numbers(db, owner_id).get(sub_id, sub_id)


def _subs_for_owner(db: Database, owner_id: int) -> list[Subscription]:
    """Real subs normally; only demo rows while Demo mode is on."""
    demo = demo_mode.is_active(owner_id)
    return [s for s in db.get_subscriptions_by_owner(owner_id) if bool(s.is_demo) == demo]


def _sub_in_current_mode(sub: Subscription, owner_id: int) -> bool:
    return bool(sub.is_demo) == demo_mode.is_active(owner_id)


_CART_BETA_ID = "deleted-subscriptions-cart"


def _deleted_subscriptions_cart_enabled(db: Database, user_id: int) -> bool:
    return beta_features.is_enabled(db, user_id, _CART_BETA_ID)


def _format_pause_until(until_ts: int, lang: str) -> str:
    dt = datetime.fromtimestamp(until_ts, tz=timezone.utc).astimezone(SCHEDULE_TZ)
    return f"{dt.day:02d}.{dt.month:02d}.{dt.year} {dt.hour:02d}:{dt.minute:02d}"


def _subs_kb(lang: str, db: Database, user_id: int) -> ReplyKeyboardMarkup:
    """Sticky for My subscriptions exits — always main_menu (delete/cart/pause are inline)."""
    _ = db
    return _menu(lang, user_id)


def _subs_inline(
    lang: str, db: Database, user_id: int, *, delete: bool = False
) -> InlineKeyboardMarkup:
    return subscriptions_menu_inline(
        lang,
        delete=delete,
        cart=_deleted_subscriptions_cart_enabled(db, user_id),
        pause_notifications=_pause_notifications_enabled(db, user_id),
    )


def _subs_action_rows(
    lang: str, db: Database, user_id: int, *, delete: bool = True
) -> list[list[InlineKeyboardButton]]:
    """Delete / Cart / Pause — append after list actions (delete only on the list)."""
    return list(_subs_inline(lang, db, user_id, delete=delete).inline_keyboard)


async def _send_subs_panel(
    bot,
    chat_id: int,
    lang: str,
    db: Database,
    user_id: int,
    *,
    text: str | None = None,
) -> None:
    """Pulse main sticky; one message with optional Cart/Pause inline."""
    await _pulse_reply_keyboard(
        bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )
    panel = _subs_inline(lang, db, user_id)
    await bot.send_message(
        chat_id,
        text or t("menu_subs", lang),
        reply_markup=panel if panel.inline_keyboard else None,
    )


def import_followed_as_subscriptions(
    db: Database,
    owner_id: int,
    followed: list[dict],
    *,
    template: str,
    limit: int,
    prune_missing: bool = False,
    enabled: bool = False,
    is_demo: bool = False,
    delete_to_cart: bool = False,
) -> tuple[int, int, int, list[str], list[Subscription], list[dict[str, str]]]:
    """Create DM subscriptions from Helix followed channels.

    Import path keeps enabled=False (paused). Periodic sync passes enabled=True.
    New rows are marked from_twitch_sync=True. When prune_missing=True, pristine
    sync-origin subs absent from follows are deleted; edited/manual leftovers are
    returned in ask_streamers for user confirmation.
    Returns (imported, skipped, limited, removed_names, new_subs, ask_streamers).
    """
    existing_subs = [
        s for s in db.get_subscriptions_by_owner(owner_id) if s.is_demo is is_demo
    ]
    existing = {s.twitch_user_id for s in existing_subs}
    count = len(existing)
    imported = skipped = limited = 0
    new_subs: list[Subscription] = []
    seen_follow: set[str] = set()
    follow_ids: set[str] = set()
    for channel in followed:
        twitch_user_id = str(channel.get("broadcaster_id") or "")
        login = str(channel.get("broadcaster_login") or "").strip().lower()
        if not twitch_user_id or not login:
            continue
        if twitch_user_id in seen_follow:
            continue
        seen_follow.add(twitch_user_id)
        follow_ids.add(twitch_user_id)
        if twitch_user_id in existing:
            skipped += 1
            continue
        if count >= limit:
            limited += 1
            continue
        sub_enabled = False
        if enabled:
            sub_enabled = prem.may_enable_subscription(
                db, owner_id, demo=is_demo, twitch_username=login
            )
        sub_id = db.add_subscription(
            owner_id=owner_id,
            twitch_username=login,
            twitch_user_id=twitch_user_id,
            message_template=template,
            dest_type="dm",
            chat_id=owner_id,
            thread_id=None,
            disable_link_preview=True,
            enabled=sub_enabled,
            from_twitch_sync=True,
            suppress_repeat_minutes=prem.suppress_repeat_minutes_for_create(
                twitch_username=login, is_demo=is_demo
            ),
            is_demo=is_demo,
        )
        sub = db.get_subscription(sub_id, owner_id)
        if sub:
            new_subs.append(sub)
        existing.add(twitch_user_id)
        count += 1
        imported += 1
    removed_names: list[str] = []
    ask_streamers: list[dict[str, str]] = []
    if prune_missing:
        sync = db.get_twitch_sync(owner_id)
        if sync and sync.twitch_user_id:
            follow_ids.add(str(sync.twitch_user_id))
        removed_names = db.delete_synced_subscriptions_missing(
            owner_id, follow_ids, to_cart=delete_to_cart
        )
        ask_streamers = db.get_unfollowed_manual_alert_streamers(
            owner_id, follow_ids, is_demo=is_demo
        )
    return imported, skipped, limited, removed_names, new_subs, ask_streamers


LEGACY_IMPORT_TEMPLATES = frozenset(
    {
        "Streamer {username} went live with {game}",
        "Стример {username} вышел в эфир с игрой {game}",
    }
)


def migrate_import_sync_subscriptions(
    db: Database, *, dry_run: bool = False
) -> tuple[int, int]:
    """Refresh import/sync subs still on the legacy default template; disable link preview.

    Returns (templates_updated, preview_updated).
    """
    templates_updated = preview_updated = 0
    for owner_id in db.get_all_owner_ids():
        locale = db.get_user_locale(owner_id) or DEFAULT_LOCALE
        lang = "ru" if str(locale).lower().startswith("ru") else "en"
        new_template = t("import_default_template", lang)
        for sub in db.get_subscriptions_by_owner(owner_id):
            if not sub.from_twitch_sync:
                continue
            fields: dict[str, object] = {}
            if sub.message_template in LEGACY_IMPORT_TEMPLATES:
                fields["message_template"] = new_template
            if not sub.disable_link_preview:
                fields["disable_link_preview"] = True
            if not fields:
                continue
            if dry_run:
                if "message_template" in fields:
                    templates_updated += 1
                if "disable_link_preview" in fields:
                    preview_updated += 1
                continue
            if db.update_subscription(
                sub.id, owner_id, mark_sync_edited=False, **fields
            ):
                if "message_template" in fields:
                    templates_updated += 1
                if "disable_link_preview" in fields:
                    preview_updated += 1
    return templates_updated, preview_updated


def _import_result_keyboard(
    lang: str,
    subs: list[Subscription],
    *,
    free_active_limit: int | None = None,
) -> InlineKeyboardMarkup:
    """Post-import: enable + edit per channel (no shared-only keyboard)."""
    if free_active_limit is not None and free_active_limit > 0:
        enable_label = t("enable_first_n", lang, limit=free_active_limit)
    else:
        enable_label = t("enable_all", lang)
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(enable_label, callback_data="enable_all")]
    ]
    seen: set[str] = set()
    unique: list[Subscription] = []
    for sub in subs:
        if sub.twitch_user_id in seen:
            continue
        seen.add(sub.twitch_user_id)
        unique.append(sub)
    for i, sub in enumerate(unique, 1):
        tag = f"#{i} {sub.twitch_username}"
        if (
            free_active_limit is not None
            and free_active_limit > 0
            and not sub.enabled
            and i <= free_active_limit
        ):
            tag = f"{tag} · {i}/{free_active_limit}"
        enable_label = f"{t('toggle_on', lang) if sub.enabled else t('toggle_off', lang)} {tag}"
        rows.append(
            [
                InlineKeyboardButton(
                    _inline_btn_label(enable_label),
                    callback_data=f"imp_en:{sub.id}",
                ),
                InlineKeyboardButton(
                    _inline_btn_label(f"{t('sub_list_edit', lang)} #{i} {sub.twitch_username}"),
                    callback_data=f"edit:{sub.id}",
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


def _format_sub_line(
    sub: Subscription,
    lang: str,
    sub_num: int,
    *,
    chat_display: str | None = None,
    thread_display: str | None = None,
) -> str:
    # Order: alert_settings.ALERT_SETTING_ORDER (when active); omit off/default.
    # Enforced by self_check.check_alert_setting_order.
    from custom_buttons import parse_custom_buttons

    status = "✅" if sub.enabled else "⏸"
    chat_label = html.escape(
        chat_display if chat_display is not None else str(sub.chat_id)
    )
    keywords = html.escape(sub.ignore_keywords or "")
    settings: list[str] = []
    if getattr(sub, "notify_on_drops", False):
        settings.append(t("sub_list_alert_drops", lang))
        from handlers.notifications import category_watch_cooldown_minutes

        cd = category_watch_cooldown_minutes(sub)
        if cd <= 0:
            settings.append(t("sub_list_game_cooldown_off", lang))
        else:
            settings.append(t("sub_list_game_cooldown", lang, minutes=cd))
    elif is_release_watch_sub(sub):
        settings.append(t("sub_list_alert_release", lang))
        from db.models import parse_release_watch_prefs

        prefs = parse_release_watch_prefs(sub.release_watch_prefs)
        if prefs is not None:
            settings.append(
                t("sub_list_release_days", lang, days=prefs.days_before)
            )
            if prefs.date_unknown or not prefs.platforms:
                settings.append(t("sub_list_release_date_unknown", lang))
            else:
                from handlers.release_watch import _format_release_date

                date_bits = []
                for p in prefs.platforms[:5]:
                    date_s = _format_release_date(int(p.date), lang)
                    pname = html.escape(p.platform_name or "—")
                    date_bits.append(f"{date_s} · {pname}")
                if date_bits:
                    settings.append(
                        t(
                            "sub_list_release_dates",
                            lang,
                            dates=", ".join(date_bits),
                        )
                    )
    elif is_giveaway_watch_sub(sub):
        settings.append(t("sub_list_alert_giveaway_watch", lang))
        from db.models import parse_giveaway_watch_prefs

        prefs = parse_giveaway_watch_prefs(sub.giveaway_watch_prefs)
        if prefs is not None:
            if prefs.platforms:
                names = ", ".join(
                    html.escape(p.platform_name or "—") for p in prefs.platforms[:5]
                )
                settings.append(
                    t("sub_list_giveaway_watch_platforms", lang, platforms=names)
                )
            else:
                settings.append(t("sub_list_giveaway_watch_any_platform", lang))
            cut = prefs.deal_cut_min
            if cut is not None and 0 <= int(cut) <= 99:
                settings.append(
                    t("sub_list_giveaway_watch_discount", lang, cut=int(cut))
                )
            else:
                settings.append(t("sub_list_giveaway_watch_discount_free", lang))
    elif is_category_watch_sub(sub):
        settings.append(t("sub_list_alert_game", lang))
        from handlers.notifications import category_watch_cooldown_minutes

        cd = category_watch_cooldown_minutes(sub)
        if cd <= 0:
            settings.append(t("sub_list_game_cooldown_off", lang))
        else:
            settings.append(t("sub_list_game_cooldown", lang, minutes=cd))
    elif sub.notify_on_end:
        settings.append(t("sub_list_alert_end", lang))
    elif sub.notify_on_category_change:
        settings.append(t("sub_list_alert_category", lang))
    elif sub.schedule_reminder_minutes > 0 and not sub.notify_on_live:
        settings.append(t("sub_list_alert_upcoming", lang))
    else:
        settings.append(t("sub_list_alert_live", lang))
    if sub.image_file_id:
        if is_stream_video_preview_image(sub.image_file_id):
            settings.append(t("sub_list_image_stream_video_preview", lang))
        elif is_stream_file_video_preview_image(sub.image_file_id):
            settings.append(t("sub_list_image_stream_file_video_preview", lang))
        elif is_stream_preview_image(sub.image_file_id):
            settings.append(t("sub_list_image_stream_preview", lang))
        elif is_game_cover_image(sub.image_file_id):
            settings.append(t("sub_list_image_game_cover", lang))
        elif is_ai_game_cover_image(sub.image_file_id):
            settings.append(t("sub_list_image_ai_cover", lang))
        else:
            pos = (sub.image_position or "").strip()
            if pos == "after":
                settings.append(t_bullet("image_after_note", lang))
            else:
                settings.append(t_bullet("image_before_note", lang))
    if sub.strip_name_mentions:
        settings.append(t("sub_list_strip_yes", lang))
    if sub.ignore_keywords.strip() and sub.use_global_ignore:
        settings.append(
            t_bullet("ignore_keywords_yes_global_note", lang, keywords=keywords)
        )
    elif sub.ignore_keywords.strip():
        settings.append(t_bullet("ignore_keywords_yes_note", lang, keywords=keywords))
    elif sub.use_global_ignore:
        settings.append(t_bullet("ignore_keywords_global_only_note", lang))
    cats = parse_category_filter(getattr(sub, "category_filter", "") or "")
    if cats:
        settings.append(
            t(
                "sub_list_category_filter",
                lang,
                list=", ".join(html.escape(c["name"]) for c in cats),
            )
        )
    is_upcoming = (
        sub.schedule_reminder_minutes > 0
        and not sub.notify_on_live
        and not sub.notify_on_end
        and not sub.notify_on_category_change
    )
    if not is_upcoming:
        if sub.delay_minutes > 0:
            settings.append(
                t_bullet("delay_yes_note", lang, minutes=sub.delay_minutes)
            )
        if sub.notify_on_end and bool(getattr(sub, "end_edit_live_alert", False)):
            settings.append(t("sub_list_end_edit_yes", lang))
        if (
            not sub.notify_on_category_change
            and not sub.notify_on_end
            and not is_category_watch_sub(sub)
            and not is_drops_sub(sub)
        ):
            repeat_m = prem.effective_suppress_repeat_minutes(sub)
            if repeat_m > 0:
                settings.append(
                    t("sub_list_repeat_mute", lang, minutes=repeat_m)
                )
            from alert_repeats import (
                format_repeat_notify_minutes,
                parse_repeat_notify_minutes,
            )

            reps = parse_repeat_notify_minutes(
                getattr(sub, "repeat_notify_minutes", "")
            )
            if reps:
                settings.append(
                    t(
                        "sub_list_repeats",
                        lang,
                        minutes=format_repeat_notify_minutes(reps),
                    )
                )
            if bool(getattr(sub, "block_overlap", False)):
                settings.append(t("sub_list_overlap_block", lang))
            if bool(getattr(sub, "block_repeat_when_last", False)):
                settings.append(t("sub_list_overlap_block_repeats", lang))
    if sub.dest_type != "dm" and sub.delete_previous:
        settings.append(t("sub_list_delete_yes", lang))
    if sub.dest_type != "dm" and getattr(sub, "pin_message", False):
        settings.append(t("sub_list_pin_yes", lang))
    custom_btns = parse_custom_buttons(getattr(sub, "custom_buttons", None))
    if custom_btns:
        settings.append(t("sub_list_custom_buttons", lang, count=len(custom_btns)))
    import multistream as ms

    ms_channels = ms.parse_multistream_channels(
        getattr(sub, "multistream_channels", None)
    )
    if ms_channels:
        settings.append(t("sub_list_multistream", lang, count=len(ms_channels)))
    if getattr(sub, "notify_on_collab", False) and (
        getattr(sub, "collab_message_template", "") or ""
    ).strip():
        settings.append(t("sub_list_collab", lang))
    if getattr(sub, "attach_live_remind_button", False):
        settings.append(t("sub_list_live_remind_yes", lang))
    if getattr(sub, "notify_on_schedule_cancel", False) and (
        getattr(sub, "schedule_cancel_template", "") or ""
    ).strip():
        settings.append(t("sub_list_schedule_cancel_yes", lang))
    if getattr(sub, "top_donations", False):
        settings.append(t("sub_list_top_donations_yes", lang))
    if (
        not sub.image_file_id
        and sub.disable_link_preview
        and template_has_link(sub.message_template or "")
    ):
        settings.append(t_bullet("preview_off", lang))
    if sub.schedule_reminder_configured and sub.schedule_reminder_minutes > 0:
        settings.append(
            t_bullet(
                "schedule_reminder_yes_note",
                lang,
                minutes=sub.schedule_reminder_minutes,
            )
        )
        if bool(getattr(sub, "schedule_reminder_block_repeats", False)):
            settings.append(t("sub_list_schedule_block_repeats_yes", lang))
    settings.append(
        t(
            "sub_list_dest",
            lang,
            dest=html.escape(dest_label(sub.dest_type, lang)),
            chat_id=chat_label,
        )
    )
    if sub.thread_id:
        thread_label = html.escape(
            thread_display if thread_display is not None else str(sub.thread_id)
        )
        settings.append(t("sub_list_thread", lang, thread_id=thread_label))
    uname = html.escape(sub.twitch_username or "")
    return (
        f"{status} #{sub_num} — {uname}\n"
        + "\n".join(f"   {line}" for line in settings)
    )


def _subs_page_nav_row(prefix: str, page: int, total: int) -> list[InlineKeyboardButton]:
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹", callback_data=f"{prefix}:{page - 1}"))
    nav.append(
        InlineKeyboardButton(f"{page + 1}/{total}", callback_data=f"{prefix}:noop")
    )
    if page < total - 1:
        nav.append(InlineKeyboardButton("›", callback_data=f"{prefix}:{page + 1}"))
    return nav


async def _bot_username(bot, bot_data: dict | None = None) -> str:
    if bot_data is not None:
        cached = bot_data.get("bot_username")
        if cached:
            return str(cached)
    me = await bot.get_me()
    username = (me.username or "").strip()
    if bot_data is not None and username:
        bot_data["bot_username"] = username
    return username


def _share_enabled(db: Database, owner_id: int) -> bool:
    return beta_features.is_enabled(db, owner_id, _SHARE_BETA_ID)


def _share_link_for_sub(
    db: Database, owner_id: int, sub: Subscription, bot_username: str
) -> str | None:
    if not bot_username:
        return None
    if not _share_enabled(db, owner_id):
        return None
    token = db.ensure_alert_share_token(
        owner_id, sub.id, _subscription_cart_snapshot(sub)
    )
    return f"https://t.me/{bot_username}?start=share_{token}"


def _alert_type_from_sub(sub: Subscription) -> str:
    if getattr(sub, "notify_on_drops", False):
        return "drops"
    if (getattr(sub, "giveaway_watch_prefs", "") or "").strip():
        return "giveaway_watch"
    if (getattr(sub, "release_watch_prefs", "") or "").strip():
        return "release"
    if (getattr(sub, "category_watch_prefs", "") or "").strip():
        return "game"
    if sub.notify_on_category_change:
        return "category"
    if sub.notify_on_end:
        return "end"
    if sub.schedule_reminder_minutes > 0 and not sub.notify_on_live:
        return "upcoming"
    return "live"


async def open_subscriptions_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Legacy entry (old «Manage subscriptions» keyboard) → my subscriptions list."""
    await list_subscriptions(update, context)


async def open_cart_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = reply_chat_id(update)
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        await _send_subs_panel(context.bot, chat_id, lang, db, user_id)
        return
    is_demo = demo_mode.is_active(user_id)
    days = prem.deleted_subscriptions_cart_days(db, user_id)
    items = db.list_deleted_subscriptions(
        user_id, days=days, is_demo=is_demo, limit=100
    )
    types, kind, view = _store_delete_cart_state(
        context,
        items,
        days=days,
        kind=None,
        selected=set(),
        owner_id=user_id,
    )
    parse_mode = None
    disable_preview = False
    if not items:
        text = t("cart_empty", lang, days=days)
        markup = None
    elif kind is None and len(types) > 1:
        text = t("cart_type_pick", lang)
        markup = _alert_type_pick_keyboard(lang, types, "delete_cart_type")
    else:
        if not view:
            text = t("cart_empty", lang, days=days)
            markup = None
        else:
            text, markup = await _compose_delete_cart_message(
                context.bot,
                context,
                lang,
                view,
                set(),
                days=days,
                owner_id=user_id,
            )
            parse_mode = ParseMode.HTML
            disable_preview = True
    await _pulse_reply_keyboard(
        context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )
    await context.bot.send_message(
        chat_id,
        text,
        reply_markup=markup,
        parse_mode=parse_mode,
        disable_web_page_preview=disable_preview,
    )


async def on_menu_subs_cart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inline My subscriptions → Cart."""
    query = update.callback_query
    if not query:
        return
    await query.answer()
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    await open_cart_menu(update, context)


async def on_menu_subs_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Inline My subscriptions → multi-select delete."""
    query = update.callback_query
    if not query:
        return
    await query.answer()
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    await open_delete_menu(update, context)


async def start_pause_from_menu_subs(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Inline My subscriptions → Pause (conversation entry)."""
    query = update.callback_query
    if query:
        await query.answer()
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
    return await start_pause_notifications(update, context)


async def start_pause_notifications(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _pause_notifications_enabled(db, user_id):
        return ConversationHandler.END
    text = t("pause_notifications_prompt", lang)
    until = db.get_notifications_paused_until(user_id)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    if until > now_ts:
        text = (
            text
            + "\n\n"
            + t(
                "pause_notifications_current",
                lang,
                until=_format_pause_until(until, lang),
            )
        )
    await update.effective_message.reply_text(
        text,
        reply_markup=_wizard(lang, back=False),
    )
    return _sub_states()["PAUSE_ALERTS_DAYS"]


async def receive_pause_notifications_days(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _pause_notifications_enabled(db, user_id):
        await update.effective_message.reply_text(
            t("menu_subs", lang),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        await update.effective_message.reply_text(
            t("cancelled", lang),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        return ConversationHandler.END
    if not raw.isdigit() or int(raw) > _PAUSE_DAYS_MAX:
        await update.effective_message.reply_text(
            t("pause_notifications_invalid", lang, max_days=_PAUSE_DAYS_MAX)
        )
        return _sub_states()["PAUSE_ALERTS_DAYS"]
    days = int(raw)
    if days == 0:
        db.set_notifications_paused_until(user_id, 0)
        text = t("pause_notifications_resumed", lang)
    else:
        until = int(
            (datetime.now(timezone.utc) + timedelta(days=days)).timestamp()
        )
        db.set_notifications_paused_until(user_id, until)
        text = t(
            "pause_notifications_applied",
            lang,
            days=days,
            until=_format_pause_until(until, lang),
        )
    analytics.capture(user_id, "notifications_paused", {"days": days})
    await update.effective_message.reply_text(
        text,
        reply_markup=_subs_kb(lang, db, user_id),
    )
    return ConversationHandler.END


async def cancel_pause_notifications(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    context.user_data.clear()
    await update.effective_message.reply_text(
        t("cancelled", lang),
        reply_markup=_subs_kb(lang, db, user_id),
    )
    return ConversationHandler.END


def _parse_pause_sub_start_arg(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text.startswith("pause_"):
        return None
    try:
        sub_id = int(text[6:])
    except ValueError:
        return None
    return sub_id if sub_id > 0 else None


def _pause_subscription_from_alert(
    db: Database, user_id: int, sub_id: int
) -> tuple[str, str, Subscription | None]:
    """Disable one owned subscription from an alert pause control.

    Returns (status, channel, sub) where status is done|already|not_found.
    """
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        return "not_found", "", None
    channel = (sub.twitch_username or "").strip() or str(sub_id)
    if not sub.enabled:
        return "already", channel, sub
    new_state = db.toggle_subscription(sub_id, user_id)
    if new_state is None or new_state:
        return "not_found", channel, sub
    return "done", channel, sub


def _markup_without_alert_pause(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    if markup is None:
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for row in markup.inline_keyboard:
        kept = [
            b
            for b in row
            if not (b.callback_data or "").startswith("alert_pause:")
            and "start=pause_" not in (b.url or "")
        ]
        if kept:
            rows.append(kept)
    if not rows:
        return None
    return InlineKeyboardMarkup(rows)


async def handle_pause_sub_start_arg(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Handle legacy /start pause_{sub_id} deep links from older alert messages.

    Disables that subscription for the owner. Returns True when consumed.
    """
    args = context.args
    if not args:
        return False
    sub_id = _parse_pause_sub_start_arg(args[0])
    if sub_id is None:
        return False
    user = update.effective_user
    if user is None or getattr(user, "is_bot", False) is True:
        return True
    user_id = user.id
    db: Database = context.application.bot_data["db"]
    db.upsert_user(user_id)
    lang = db.get_user_locale(user_id) or DEFAULT_LOCALE
    status, channel, sub = _pause_subscription_from_alert(db, user_id, sub_id)
    if status == "not_found":
        await update.effective_message.reply_text(
            t("alert_pause_not_found", lang),
            reply_markup=_menu(lang, user_id),
        )
        return True
    if status == "already":
        await update.effective_message.reply_text(
            t("alert_pause_already", lang, channel=channel),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        return True
    analytics.capture(
        user_id,
        "subscription_paused_from_alert",
        {
            "subscription_id": sub_id,
            "twitch_username": sub.twitch_username if sub else "",
            "alert_type": _alert_type_from_sub(sub) if sub else "",
            "dest_type": sub.dest_type if sub else "",
            "via": "start",
        },
    )
    await update.effective_message.reply_text(
        t("alert_pause_done", lang, channel=channel),
        reply_markup=_subs_kb(lang, db, user_id),
    )
    return True


async def on_alert_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pause subscription from the inline button on a DM alert message."""
    query = update.callback_query
    if query is None or query.from_user is None:
        return
    data = query.data or ""
    try:
        sub_id = int(data.split(":", 1)[1])
    except (IndexError, ValueError):
        try:
            await query.answer()
        except BadRequest:
            pass
        return
    user_id = query.from_user.id
    request_context.annotate(subscription_id=sub_id)
    db: Database = context.application.bot_data["db"]
    lang = db.get_user_locale(user_id) or DEFAULT_LOCALE
    status, channel, sub = _pause_subscription_from_alert(db, user_id, sub_id)
    if status == "not_found":
        try:
            await query.answer(t("alert_pause_not_found", lang), show_alert=True)
        except BadRequest:
            pass
        return
    toast = (
        t("alert_pause_already", lang, channel=channel)
        if status == "already"
        else t("alert_pause_done", lang, channel=channel)
    )
    try:
        await query.answer(toast[:200])
    except BadRequest:
        return
    if status == "done" and sub is not None:
        analytics.capture(
            user_id,
            "subscription_paused_from_alert",
            {
                "subscription_id": sub_id,
                "twitch_username": sub.twitch_username,
                "alert_type": _alert_type_from_sub(sub),
                "dest_type": sub.dest_type,
                "via": "callback",
            },
        )
    # Drop the pause control so a second tap is not needed.
    new_markup = _markup_without_alert_pause(query.message.reply_markup if query.message else None)
    try:
        await query.edit_message_reply_markup(reply_markup=new_markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug("alert_pause markup edit failed: %s", exc)


def _import_oauth_authorize_keyboard(lang: str, url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("import_oauth_button", lang), url=url)],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="import_oauth:cancel"
                )
            ],
        ]
    )


def _import_oauth_manual_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("import_oauth_manual_button", lang),
                    callback_data="import_oauth:manual",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="import_oauth:cancel"
                )
            ],
        ]
    )


def _import_oauth_sync_note_suffix(lang: str, sync) -> str:
    if sync is None or sync.period_days <= 0:
        return ""
    return "\n\n" + t(
        "import_oauth_sync_note",
        lang,
        days=sync.period_days,
        btn_settings=btn("settings", lang),
    )


async def start_twitch_import(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from config import MAX_SUBSCRIPTIONS_PER_OWNER, twitch_oauth_redirect_uri
    from health import create_pending_login_state

    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    redirect_uri = twitch_oauth_redirect_uri()
    if not redirect_uri:
        await update.effective_message.reply_text(
            t("import_oauth_unavailable", lang),
            reply_markup=_menu(lang, user_id),
        )
        return
    if len(_subs_for_owner(db, user_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        await update.effective_message.reply_text(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER),
            reply_markup=_menu(lang, user_id),
        )
        return
    sync = db.get_twitch_sync(user_id)
    analytics.capture(user_id, "twitch_import_started")
    if sync and (sync.refresh_token or "").strip():
        prompt = t("import_oauth_saved_prompt", lang) + _import_oauth_sync_note_suffix(
            lang, sync
        )
        await update.effective_message.reply_text(
            prompt,
            reply_markup=_import_oauth_manual_keyboard(lang),
        )
        return
    twitch: TwitchClient = context.application.bot_data["twitch"]
    state = create_pending_login_state(user_id, lang)
    url = twitch.build_authorize_url(redirect_uri=redirect_uri, state=state)
    prompt = t("import_oauth_prompt", lang) + _import_oauth_sync_note_suffix(lang, sync)
    await update.effective_message.reply_text(
        with_oauth_legal(prompt, lang),
        reply_markup=_import_oauth_authorize_keyboard(lang, url),
    )


async def cancel_twitch_import(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    await query.edit_message_text(t("cancelled", lang))
    await context.bot.send_message(
        user_id, t("menu_subs", lang), reply_markup=_subs_kb(lang, db, user_id)
    )


async def on_import_oauth_manual(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """One-time follow import using a stored twitch_sync refresh token."""
    from config import twitch_oauth_redirect_uri
    from health import create_pending_login_state

    query = update.callback_query
    try:
        await query.answer()
    except BadRequest:
        return
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    sync = db.get_twitch_sync(user_id)
    if not sync or not (sync.refresh_token or "").strip():
        await query.edit_message_text(t("import_pending_expired", lang))
        return
    twitch: TwitchClient = context.application.bot_data["twitch"]

    async def _show_reauth() -> None:
        redirect_uri = twitch_oauth_redirect_uri()
        if not redirect_uri:
            await query.edit_message_text(t("import_oauth_unavailable", lang))
            return
        state = create_pending_login_state(user_id, lang)
        url = twitch.build_authorize_url(redirect_uri=redirect_uri, state=state)
        await query.edit_message_text(
            t("import_oauth_manual_failed", lang),
            reply_markup=_import_oauth_authorize_keyboard(lang, url),
        )

    async with request_progress(context.bot, user_id, lang):
        try:
            token_data = await asyncio.to_thread(
                twitch.refresh_user_token, sync.refresh_token
            )
            access = token_data.get("access_token") or ""
            refresh = token_data.get("refresh_token") or sync.refresh_token
            followed = await asyncio.to_thread(
                twitch.get_followed_channels, access, sync.twitch_user_id
            )
        except Exception:
            logger.exception("Manual Twitch import failed for owner %s", user_id)
            db.delete_twitch_sync(user_id)
            await _show_reauth()
            return

        db.update_twitch_sync_tokens(
            user_id,
            refresh,
            last_sync_at=datetime.now(timezone.utc).isoformat(),
            next_sync_at=sync.next_sync_at,
        )
        imported, skipped, limited, removed_names, new_subs, ask_streamers = (
            await _run_followed_import(context.application, user_id, followed)
        )
    await _deliver_import_result(
        context.application,
        user_id,
        lang,
        imported,
        skipped,
        limited,
        new_subs,
        removed_names=removed_names,
        ask_streamers=ask_streamers,
    )


_CHAT_NAME_FETCH_CONCURRENCY = 8


async def _format_subs_overview_lines(
    bot,
    db: Database,
    owner_id: int,
    lang: str,
    *,
    subs: list[Subscription] | None = None,
    bot_username: str = "",
) -> tuple[list[str], list[Subscription]]:
    if subs is None:
        subs = _subs_for_owner(db, owner_id)
    numbers = _owner_sub_numbers(db, owner_id)
    chat_names: dict[int, str] = {}
    unique_tg: dict[int, Subscription] = {}
    for sub in subs:
        if sub.dest_type in ("discord", "webhook", "max", "vk"):
            continue
        if sub.chat_id not in unique_tg:
            unique_tg[sub.chat_id] = sub
    if unique_tg:
        sem = asyncio.Semaphore(_CHAT_NAME_FETCH_CONCURRENCY)

        async def _prefetch(sample: Subscription) -> None:
            async with sem:
                await _resolve_chat_display_name(bot, sample, cache=chat_names)

        await asyncio.gather(*(_prefetch(s) for s in unique_tg.values()))
    lines: list[str] = []
    for sub in subs:
        sub_num = numbers.get(sub.id, sub.id)
        try:
            if sub.dest_type == "discord":
                from discord_webhook import mask_webhook_url
                from token_crypto import try_decrypt_secret

                plain = try_decrypt_secret(
                    str(getattr(sub, "discord_webhook", "") or "")
                )
                chat_display = (
                    mask_webhook_url(plain or "")
                    if plain
                    else dest_label("discord", lang)
                )
            elif sub.dest_type == "webhook":
                import outbound_webhook as owh
                from token_crypto import try_decrypt_secret

                plain = try_decrypt_secret(
                    str(getattr(sub, "webhook_url", "") or "")
                )
                chat_display = (
                    owh.mask_webhook_url(plain or "")
                    if plain
                    else dest_label("webhook", lang)
                )
            elif sub.dest_type == "max":
                chat_display = dest_label("max", lang)
            elif sub.dest_type == "vk":
                chat_display = (
                    f"{dest_label('vk', lang)} (vk.com/club{sub.chat_id})"
                    if sub.chat_id
                    else dest_label("vk", lang)
                )
            else:
                chat_display = await _resolve_chat_display_name(
                    bot, sub, cache=chat_names
                )
            lines.append(
                _format_sub_line(
                    sub,
                    lang,
                    sub_num,
                    chat_display=chat_display,
                )
            )
        except Exception:
            logger.exception("Failed to format subscription %s for list", sub.id)
            uname = html.escape(sub.twitch_username or "")
            lines.append(
                f"{'✅' if sub.enabled else '⏸'} #{sub_num} — {uname}"
            )
    return lines, subs


def _sub_action_tag(num: int, username: str) -> str:
    name = (username or "").strip()
    return f"#{num} {name}" if name else f"#{num}"


def _subs_toggle_keyboard(
    db: Database, owner_id: int, lang: str, subs: list[Subscription]
) -> list[list[InlineKeyboardButton]]:
    """Per subscription: two rows of actions (toggle/edit; delete[+share if beta])."""
    show_share = _share_enabled(db, owner_id)
    numbers = _owner_sub_numbers(db, owner_id)
    rows: list[list[InlineKeyboardButton]] = []
    for s in subs:
        num = numbers.get(s.id, s.id)
        tag = _sub_action_tag(num, s.twitch_username or "")
        toggle_label = (
            f"{t('toggle_on', lang) if s.enabled else t('toggle_off', lang)} {tag}"
        )
        row1 = [
            InlineKeyboardButton(
                _inline_btn_label(toggle_label),
                callback_data=f"toggle:{s.id}",
            ),
            InlineKeyboardButton(
                _inline_btn_label(f"{t('sub_list_edit', lang)} {tag}"),
                callback_data=f"edit:{s.id}",
            ),
        ]
        rows.append(row1)
        row2 = [
            InlineKeyboardButton(
                _inline_btn_label(f"{t('sub_list_delete', lang)} {tag}"),
                callback_data=f"list_del:{s.id}",
            )
        ]
        if show_share:
            row2.append(
                InlineKeyboardButton(
                    _inline_btn_label(f"{t('sub_list_share_short', lang)} {tag}"),
                    callback_data=f"share_show:{s.id}",
                )
            )
        rows.append(row2)
    return rows


def _build_subs_list_pages(
    title: str,
    blocks: list[tuple[str, Subscription]],
) -> list[tuple[str, list[Subscription]]]:
    # Cap by card count (_PICK_PAGE_SIZE) so large categories keep a usable
    # keyboard; also split when HTML would exceed _SUBS_LIST_PAGE_LIMIT.
    pages: list[tuple[str, list[Subscription]]] = []
    buf = title
    page_subs: list[Subscription] = []
    for block, sub in blocks:
        candidate = f"{buf}\n{block}" if buf else block
        over_chars = len(candidate) > _SUBS_LIST_PAGE_LIMIT
        over_count = len(page_subs) >= _PICK_PAGE_SIZE
        if buf and page_subs and (over_chars or over_count):
            pages.append((buf, page_subs))
            buf = f"{title}{block}" if title else block
            page_subs = [sub]
            if len(buf) > _SUBS_LIST_PAGE_LIMIT:
                buf = buf[: _SUBS_LIST_PAGE_LIMIT - 1].rstrip() + "…"
        else:
            buf = (
                candidate
                if len(candidate) <= _SUBS_LIST_PAGE_LIMIT
                else candidate[: _SUBS_LIST_PAGE_LIMIT - 1].rstrip() + "…"
            )
            page_subs.append(sub)
    if buf or page_subs:
        pages.append((buf, page_subs))
    return pages or [(title.strip() or "—", [])]


def _steam_sync_list_row(
    db: Database, owner_id: int, lang: str, *, list_kind: str
) -> list[InlineKeyboardButton]:
    """Toggle Steam library sync when viewing release / discount subscriptions."""
    row = db.get_steam_sync(owner_id)
    if list_kind == "giveaway_watch":
        on = bool(row and row.sync_giveaways and row.period_days > 0)
    else:
        on = bool(row and row.sync_releases and row.period_days > 0)
    mark = "✅ " if on else "⬜️ "
    return [
        InlineKeyboardButton(
            f"{mark}{t('steam_sync_list_toggle', lang)}",
            callback_data="list_steam_sync:toggle",
        )
    ]


def _subs_list_keyboard(
    db: Database,
    owner_id: int,
    lang: str,
    page_subs: list[Subscription],
    page: int,
    total: int,
    *,
    actions: bool = True,
    list_kind: str | None = None,
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    if actions:
        rows.extend(_subs_toggle_keyboard(db, owner_id, lang, page_subs))
    if total > 1:
        rows.append(_subs_page_nav_row("list_page", page, total))
    if actions and list_kind in ("release", "giveaway_watch"):
        rows.append(_steam_sync_list_row(db, owner_id, lang, list_kind=list_kind))
    if actions:
        rows.extend(_subs_action_rows(lang, db, owner_id))
    if not rows:
        return None
    return InlineKeyboardMarkup(rows)


async def _deliver_subs_list(
    *,
    bot,
    db: Database,
    owner_id: int,
    lang: str,
    subs: list[Subscription],
    reply_message,
    query=None,
    context: ContextTypes.DEFAULT_TYPE | None = None,
) -> None:
    bot_data = context.application.bot_data if context is not None else None
    bot_username = await _bot_username(bot, bot_data)
    lines, ordered = await _format_subs_overview_lines(
        bot, db, owner_id, lang, subs=subs, bot_username=bot_username
    )
    title = t("subs_list", lang)
    blocks = list(zip(lines, ordered))
    pages = _build_subs_list_pages(title, blocks)
    kinds = {_alert_type_from_sub(s) for s in ordered}
    list_kind = next(iter(kinds)) if len(kinds) == 1 else None
    if context is not None:
        context.user_data["list_pages"] = pages
        context.user_data["list_page"] = 0
        context.user_data["list_filter_kind"] = list_kind
    text, page_subs = pages[0]
    markup = _subs_list_keyboard(
        db,
        owner_id,
        lang,
        page_subs,
        0,
        len(pages),
        actions=True,
        list_kind=list_kind,
    )
    try:
        if query is not None:
            await query.edit_message_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        else:
            await reply_message.reply_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
    except BadRequest as exc:
        # Double-tap / same page — not an error.
        if _is_unchanged_message_edit(exc):
            return
        logger.exception("Failed to send subscriptions list to %s", owner_id)
        try:
            await reply_message.reply_text(
                title.strip() or "—",
                reply_markup=markup,
            )
        except (BadRequest, Forbidden):
            pass
    except Forbidden:
        logger.exception("Failed to send subscriptions list to %s", owner_id)
        try:
            await reply_message.reply_text(
                title.strip() or "—",
                reply_markup=markup,
            )
        except (BadRequest, Forbidden):
            pass


async def on_list_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":noop"):
        return
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    try:
        page = int(query.data.rsplit(":", 1)[1])
    except (TypeError, ValueError, IndexError):
        return
    pages = context.user_data.get("list_pages")
    if not isinstance(pages, list) or not pages:
        return
    page = max(0, min(page, len(pages) - 1))
    context.user_data["list_page"] = page
    text, page_subs = pages[page]
    db: Database = context.application.bot_data["db"]
    list_kind = context.user_data.get("list_filter_kind")
    markup = _subs_list_keyboard(
        db,
        user_id,
        lang,
        page_subs,
        page,
        len(pages),
        actions=True,
        list_kind=list_kind if isinstance(list_kind, str) else None,
    )
    try:
        await query.edit_message_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def on_list_page_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


async def list_subscriptions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from handlers.wizard import reject_menu_during_subscription_setup

    # /list and reply List must not wipe an active create/edit wizard session.
    if await reject_menu_during_subscription_setup(update, context, menu_key="list"):
        return
    context.user_data.clear()
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = reply_chat_id(update)
    subs = _subs_for_owner(db, user_id)
    if not subs:
        await _send_subs_panel(
            context.bot, chat_id, lang, db, user_id, text=t("no_subs", lang)
        )
        return

    # Sticky stays main_menu; Cart/Pause on type pick; Delete several only on the list.
    await _pulse_reply_keyboard(
        context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )
    types = _edit_present_types(subs)
    if len(types) > 1:
        await context.bot.send_message(
            chat_id,
            t("list_type_pick", lang),
            reply_markup=_alert_type_pick_keyboard(
                lang,
                types,
                "list_type",
                extra_rows=_subs_action_rows(lang, db, user_id, delete=False),
            ),
        )
        return
    await _deliver_subs_list(
        bot=context.bot,
        db=db,
        owner_id=user_id,
        lang=lang,
        subs=subs,
        reply_message=update.effective_message,
        context=context,
    )


async def on_list_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    kind = query.data.split(":", 1)[1]
    if kind not in _EDIT_ALERT_TYPE_ORDER:
        return
    db: Database = context.application.bot_data["db"]
    filtered = [
        s for s in _subs_for_owner(db, user_id) if _alert_type_from_sub(s) == kind
    ]
    if not filtered:
        await query.edit_message_text(t("no_subs_short", lang))
        return
    await _deliver_subs_list(
        bot=context.bot,
        db=db,
        owner_id=user_id,
        lang=lang,
        subs=filtered,
        reply_message=query.message,
        query=query,
        context=context,
    )


async def on_list_steam_sync_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Enable/disable Steam library sync from My subscriptions (releases / discounts)."""
    query = update.callback_query
    if query is None or query.from_user is None:
        return ConversationHandler.END
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    list_kind = context.user_data.get("list_filter_kind")
    steam_kind = "giveaway" if list_kind == "giveaway_watch" else "release"
    row = db.get_steam_sync(user_id)
    if steam_kind == "giveaway":
        currently_on = bool(row and row.sync_giveaways and row.period_days > 0)
    else:
        currently_on = bool(row and row.sync_releases and row.period_days > 0)
    if currently_on:
        await query.answer()
        db.upsert_steam_sync(
            owner_id=user_id,
            steam_id=row.steam_id,
            period_days=row.period_days,
            next_sync_at=row.next_sync_at,
            last_sync_at=row.last_sync_at,
            sync_giveaways=False if steam_kind == "giveaway" else None,
            sync_releases=False if steam_kind == "release" else None,
        )
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)
    else:
        if not await prem.has_feature(context.bot, db, user_id, "twitch_sync"):
            from premium_handlers import open_premium_intent_screen

            await query.answer(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))[
                    :200
                ],
                show_alert=True,
            )
            await open_premium_intent_screen(
                context.bot,
                user_id,
                lang,
                db,
                update=update,
                context=context,
                source="steam_sync_list",
                feature="twitch_sync",
            )
            return ConversationHandler.END
        from handlers.steam_library import begin_steam_sync_from_list

        return await begin_steam_sync_from_list(
            update, context, kind=steam_kind  # type: ignore[arg-type]
        )
    # Refresh current list page markup after disable.
    pages = context.user_data.get("list_pages")
    page = int(context.user_data.get("list_page") or 0)
    if not isinstance(pages, list) or not pages:
        return ConversationHandler.END
    page = max(0, min(page, len(pages) - 1))
    text, page_subs = pages[page]
    markup = _subs_list_keyboard(
        db,
        user_id,
        lang,
        page_subs,
        page,
        len(pages),
        actions=True,
        list_kind=list_kind if isinstance(list_kind, str) else "release",
    )
    try:
        await query.edit_message_reply_markup(reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    return ConversationHandler.END


_EDIT_ALERT_TYPE_ORDER = (
    "live",
    "category",
    "upcoming",
    "end",
    "drops",
    "game",
    "release",
    "giveaway_watch",
)


def _edit_present_types(subs: list[Subscription]) -> list[str]:
    present = {_alert_type_from_sub(s) for s in subs}
    return [kind for kind in _EDIT_ALERT_TYPE_ORDER if kind in present]


def _alert_type_pick_keyboard(
    lang: str,
    types: list[str],
    prefix: str,
    *,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t(f"alert_type_{kind}", lang),
                callback_data=f"{prefix}:{kind}",
            )
        ]
        for kind in types
    ]
    if extra_rows:
        rows.extend(extra_rows)
    return InlineKeyboardMarkup(rows)


def _edit_type_keyboard(lang: str, types: list[str]) -> InlineKeyboardMarkup:
    return _alert_type_pick_keyboard(lang, types, "edit_type")


def _edit_pick_keyboard(
    db: Database,
    owner_id: int,
    subs: list[Subscription],
    *,
    page: int = 0,
) -> InlineKeyboardMarkup:
    total = max(1, (len(subs) + _PICK_PAGE_SIZE - 1) // _PICK_PAGE_SIZE) if subs else 1
    page = max(0, min(page, total - 1))
    start = page * _PICK_PAGE_SIZE
    page_subs = subs[start : start + _PICK_PAGE_SIZE]
    numbers = _owner_sub_numbers(db, owner_id)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                _inline_btn_label(
                    f"✏️ #{numbers.get(s.id, s.id)} {s.twitch_username}"
                ),
                callback_data=f"edit:{s.id}",
            )
        ]
        for s in page_subs
    ]
    if total > 1:
        rows.append(_subs_page_nav_row("edit_page", page, total))
    return InlineKeyboardMarkup(rows)


def _store_edit_pick_subs(
    context: ContextTypes.DEFAULT_TYPE, subs: list[Subscription]
) -> None:
    context.user_data["edit_pick_subs"] = [s.id for s in subs]
    context.user_data["edit_pick_page"] = 0


async def edit_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.clear()
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    subs = _subs_for_owner(db, user_id)
    if not subs:
        await update.effective_message.reply_text(
            t("no_subs_short", lang),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        return

    types = _edit_present_types(subs)
    if len(types) == 1:
        text = t("edit_pick", lang)
        _store_edit_pick_subs(context, subs)
        markup = _edit_pick_keyboard(db, user_id, subs)
    else:
        text = t("edit_type_pick", lang)
        markup = _edit_type_keyboard(lang, types)
    await update.effective_message.reply_text(
        t("menu_subs", lang),
        reply_markup=_subs_kb(lang, db, user_id),
    )
    await update.effective_message.reply_text(text, reply_markup=markup)


async def on_edit_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    kind = query.data.split(":", 1)[1]
    if kind not in _EDIT_ALERT_TYPE_ORDER:
        return
    db: Database = context.application.bot_data["db"]
    filtered = [s for s in _subs_for_owner(db, user_id) if _alert_type_from_sub(s) == kind]
    if not filtered:
        await query.edit_message_text(t("no_subs_short", lang))
        return
    _store_edit_pick_subs(context, filtered)
    await query.edit_message_text(
        t("edit_pick", lang),
        reply_markup=_edit_pick_keyboard(db, user_id, filtered),
    )


async def on_edit_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":noop"):
        return
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    try:
        page = int(query.data.rsplit(":", 1)[1])
    except (TypeError, ValueError, IndexError):
        return
    db: Database = context.application.bot_data["db"]
    ids = context.user_data.get("edit_pick_subs") or []
    subs = [
        s
        for sid in ids
        if (s := db.get_subscription(int(sid), user_id)) is not None
        and _sub_in_current_mode(s, user_id)
    ]
    if not subs:
        await query.edit_message_text(t("no_subs_short", lang))
        return
    context.user_data["edit_pick_page"] = page
    try:
        await query.edit_message_reply_markup(
            reply_markup=_edit_pick_keyboard(db, user_id, subs, page=page)
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def on_edit_page_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


async def _deliver_import_result(
    application: Application,
    owner_id: int,
    lang: str,
    imported: int,
    skipped: int,
    limited: int,
    new_subs: list[Subscription],
    *,
    removed_names: list[str] | None = None,
    ask_streamers: list[dict[str, str]] | None = None,
) -> None:
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    removed_names = removed_names or []
    if imported == 0 and skipped == 0 and limited == 0 and not removed_names and not ask_streamers:
        await application.bot.send_message(
            owner_id,
            t("import_empty", lang),
            reply_markup=_menu(lang, owner_id),
        )
        analytics.capture(
            owner_id,
            "twitch_import_completed",
            {"imported": 0, "skipped": 0, "limited": 0, "removed": 0, "empty": True},
        )
        return
    limit_note = ""
    if limited:
        limit_note = t(
            "import_limit_note",
            lang,
            limit=MAX_SUBSCRIPTIONS_PER_OWNER,
            limited=limited,
        )
    removed_note = ""
    if removed_names:
        removed_note = t(
            "import_removed_note", lang, list=", ".join(removed_names)
        )
    db: Database = application.bot_data["db"]
    free_limit: int | None = None
    active_note = ""
    if imported > 0 or new_subs:
        demo = demo_mode.is_active(owner_id)
        slots = prem.active_subscription_slots(db, owner_id, demo=demo)
        if not slots.unlimited:
            free_limit = prem.free_active_limit()
            active_note = t(
                "import_active_limit_note",
                lang,
                limit=free_limit,
                slots=max(0, slots.remaining),
            )
    header = t(
        "import_success",
        lang,
        imported=imported,
        skipped=skipped,
        limit_note=limit_note,
        removed_note=removed_note,
        active_note=active_note,
    )
    markup = (
        _import_result_keyboard(lang, new_subs, free_active_limit=free_limit)
        if new_subs
        else None
    )
    analytics.capture(
        owner_id,
        "twitch_import_completed",
        {
            "imported": imported,
            "skipped": skipped,
            "limited": limited,
            "removed": len(removed_names),
            "empty": False,
            "free_active_limit": free_limit,
        },
        send_feature_flags=imported > 0,
    )
    msg = await application.bot.send_message(
        owner_id,
        header,
        reply_markup=markup,
        disable_web_page_preview=True,
    )
    await _pulse_reply_keyboard(
        application.bot, owner_id, _menu(lang, owner_id)
    )
    if new_subs:
        mid = getattr(msg, "message_id", None)
        application.bot_data.setdefault("import_result_state", {})[owner_id] = {
            "header": header,
            "sub_ids": [s.id for s in new_subs],
            "message_id": int(mid) if mid is not None else None,
        }
    await _ask_sync_unfollow_if_needed(application, owner_id, lang, ask_streamers or [])


_PENDING_SYNC_UNFOLLOW_TTL_SEC = 24 * 3600


def _pending_sync_unfollows(application: Application) -> dict[int, dict]:
    return application.bot_data.setdefault("pending_sync_unfollows", {})


async def _ask_sync_unfollow_if_needed(
    application: Application,
    owner_id: int,
    lang: str,
    ask_streamers: list[dict[str, str]],
) -> None:
    if not ask_streamers:
        return
    db: Database = application.bot_data["db"]
    if _user_notifications_paused(db, owner_id):
        return
    _pending_sync_unfollows(application)[owner_id] = {
        "streamers": ask_streamers,
        "expires": datetime.now(timezone.utc).timestamp() + _PENDING_SYNC_UNFOLLOW_TTL_SEC,
    }
    names = ", ".join(
        html.escape(s.get("user_login") or s.get("user_id") or "?")
        for s in ask_streamers
    )
    await application.bot.send_message(
        owner_id,
        t("sync_unfollow_ask", lang, list=names),
        reply_markup=sync_unfollow_keyboard(lang),
        parse_mode=ParseMode.HTML,
    )


async def on_sync_unfollow_answer(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    data = query.data or ""
    pending = _pending_sync_unfollows(context.application).pop(owner_id, None)
    if not pending or pending.get("expires", 0) < datetime.now(timezone.utc).timestamp():
        await query.edit_message_text(t("sync_unfollow_expired", lang))
        return
    streamers: list[dict[str, str]] = list(pending.get("streamers") or [])
    names = ", ".join(
        html.escape(s.get("user_login") or s.get("user_id") or "?")
        for s in streamers
    )
    if data == "sync_unfollow:yes":
        db: Database = context.application.bot_data["db"]
        ids = {str(s.get("user_id") or "").strip() for s in streamers}
        ids.discard("")
        db.delete_subscriptions_for_twitch_users(
            owner_id,
            ids,
            is_demo=demo_mode.is_active(owner_id),
            to_cart=_deleted_subscriptions_cart_enabled(db, owner_id),
        )
        await query.edit_message_text(
            t("sync_unfollow_deleted", lang, list=names),
            parse_mode=ParseMode.HTML,
        )
        return
    await query.edit_message_text(
        t("sync_unfollow_kept", lang, list=names),
        parse_mode=ParseMode.HTML,
    )


def _pending_imports(application: Application) -> dict[int, dict]:
    return application.bot_data.setdefault("pending_imports", {})


def _store_pending_import(
    application: Application,
    owner_id: int,
    followed: list[dict],
    token_info: dict[str, str] | None,
) -> None:
    _pending_imports(application)[owner_id] = {
        "followed": followed,
        "token_info": token_info or {},
        "expires": datetime.now(timezone.utc).timestamp() + _PENDING_IMPORT_TTL_SEC,
    }


def _pop_pending_import(application: Application, owner_id: int) -> dict | None:
    pending = _pending_imports(application).pop(owner_id, None)
    if not pending:
        return None
    if pending["expires"] < datetime.now(timezone.utc).timestamp():
        return None
    return pending


def _peek_pending_import(application: Application, owner_id: int) -> dict | None:
    pending = _pending_imports(application).get(owner_id)
    if not pending:
        return None
    if pending["expires"] < datetime.now(timezone.utc).timestamp():
        _pending_imports(application).pop(owner_id, None)
        return None
    return pending


def _next_sync_iso(period_days: int, *, from_dt: datetime | None = None) -> str:
    base = from_dt or datetime.now(timezone.utc)
    return (base + timedelta(days=period_days)).isoformat()


def _format_sync_next(next_sync_at: str) -> str:
    try:
        dt = datetime.fromisoformat(next_sync_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(SCHEDULE_TZ).strftime("%d.%m.%Y %H:%M MSK")
    except ValueError:
        return next_sync_at


async def _run_followed_import(
    application: Application,
    owner_id: int,
    followed: list[dict],
    *,
    prune_missing: bool = False,
    enabled: bool = False,
) -> tuple[int, int, int, list[str], list[Subscription], list[dict[str, str]]]:
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    return import_followed_as_subscriptions(
        db,
        owner_id,
        followed,
        template=t("import_default_template", lang),
        limit=MAX_SUBSCRIPTIONS_PER_OWNER,
        prune_missing=prune_missing,
        enabled=enabled,
        is_demo=demo_mode.is_active(owner_id),
        delete_to_cart=_deleted_subscriptions_cart_enabled(db, owner_id),
    )


async def complete_twitch_import(
    application: Application,
    owner_id: int,
    followed: list[dict] | None,
    error: str | None,
    token_info: dict[str, str] | None = None,
) -> None:
    purpose = (token_info or {}).get("purpose", "import")
    if purpose == "reauth":
        from oauth_tokens import complete_reauth_oauth

        await complete_reauth_oauth(application, owner_id, error, token_info)
        return
    if purpose == "schedule":
        await _complete_schedule_publish(application, owner_id, error, token_info)
        return
    if purpose == "premium":
        from premium_handlers import complete_premium_oauth

        await complete_premium_oauth(application, owner_id, error, token_info)
        return
    if purpose == "premium_channel":
        from premium_handlers import complete_premium_channel_oauth

        await complete_premium_channel_oauth(application, owner_id, error, token_info)
        return
    if purpose == "whispers":
        await complete_whisper_oauth(application, owner_id, error, token_info)
        return
    if purpose == "collab":
        from handlers.collab import complete_collab_oauth

        await complete_collab_oauth(application, owner_id, error, token_info)
        return
    if purpose == "follow_monitor":
        await complete_follow_monitor_oauth(application, owner_id, error, token_info)
        return
    if purpose == "channel_stats":
        await complete_channel_stats_oauth(application, owner_id, error, token_info)
        return
    if purpose == "ai_clips":
        await complete_ai_clips_oauth(application, owner_id, error, token_info)
        return
    if purpose == "chat":
        await complete_chat_oauth(application, owner_id, error, token_info)
        return
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    if error:
        key = "oauth_denied" if error == "access_denied" else "import_failed"
        analytics.capture(
            owner_id,
            "twitch_import_failed",
            {"error": error},
        )
        await application.bot.send_message(
            owner_id,
            t(key, lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    if followed is None:
        analytics.capture(
            owner_id,
            "twitch_import_failed",
            {"error": "no_follows"},
        )
        await application.bot.send_message(
            owner_id,
            t("import_failed", lang),
            reply_markup=_menu(lang, owner_id),
        )
        return
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    if apply_oauth_success_tokens(db, owner_id, token_info):
        await restore_after_twitch_oauth(application, owner_id)
    _store_pending_import(application, owner_id, followed, token_info)
    await application.bot.send_message(
        owner_id,
        t("import_mode_prompt", lang),
        reply_markup=import_mode_keyboard(lang),
    )


async def on_import_mode_once(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    pending = _pop_pending_import(context.application, owner_id)
    if not pending:
        await query.edit_message_text(t("import_pending_expired", lang))
        return
    await query.edit_message_text(t("import_mode_once", lang))
    imported, skipped, limited, removed_names, new_subs, ask_streamers = await _run_followed_import(
        context.application, owner_id, pending["followed"]
    )
    await _deliver_import_result(
        context.application, owner_id, lang, imported, skipped, limited, new_subs,
        removed_names=removed_names,
        ask_streamers=ask_streamers,
    )


async def on_import_mode_sync(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    db: Database = context.application.bot_data["db"]
    if not await prem.has_feature(context.bot, db, owner_id, "twitch_sync"):
        return await _show_premium_gate(
            update, context, feature="sync", first_step=True
        )
    pending = _peek_pending_import(context.application, owner_id)
    if not pending:
        await query.edit_message_text(t("import_pending_expired", lang))
        return ConversationHandler.END
    refresh = (pending.get("token_info") or {}).get("refresh_token") or ""
    if not refresh:
        pending = _pop_pending_import(context.application, owner_id)
        await query.edit_message_text(t("import_sync_no_refresh", lang))
        imported, skipped, limited, removed_names, new_subs, ask_streamers = await _run_followed_import(
            context.application, owner_id, pending["followed"]
        )
        await _deliver_import_result(
            context.application, owner_id, lang, imported, skipped, limited, new_subs,
            removed_names=removed_names,
            ask_streamers=ask_streamers,
        )
        return ConversationHandler.END
    context.user_data["sync_days_mode"] = "import"
    await query.edit_message_text(t("import_mode_sync", lang))
    await context.bot.send_message(
        owner_id,
        t("import_sync_days_prompt", lang),
        reply_markup=_wizard(lang, back=False),
    )
    return _sub_states()["SYNC_DAYS"]


async def receive_sync_days(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        return ConversationHandler.END
    if not raw.isdigit() or not (_SYNC_PERIOD_MIN <= int(raw) <= _SYNC_PERIOD_MAX):
        await update.effective_message.reply_text(t("import_sync_days_invalid", lang))
        return _sub_states()["SYNC_DAYS"]
    days = int(raw)
    mode = context.user_data.get("sync_days_mode", "import")
    db: Database = context.application.bot_data["db"]
    now = datetime.now(timezone.utc)
    next_at = _next_sync_iso(days, from_dt=now)

    if mode == "settings":
        if not db.set_twitch_sync_period(user_id, days, next_at):
            await update.effective_message.reply_text(
                t("sync_menu_off", lang),
                reply_markup=_settings_inline(lang, db, user_id),
            )
            return ConversationHandler.END
        if days > 0:
            from handlers.background_jobs import sync_optional_jobs

            sync_optional_jobs(context.application.job_queue, db)
        await update.effective_message.reply_text(
            t("sync_period_updated", lang, days=days),
            reply_markup=_settings_inline(lang, db, user_id),
        )
        context.user_data.pop("sync_days_mode", None)
        return ConversationHandler.END

    pending = _pop_pending_import(context.application, user_id)
    if not pending:
        await update.effective_message.reply_text(
            t("import_pending_expired", lang),
            reply_markup=_menu(lang, user_id),
        )
        return ConversationHandler.END
    token_info = pending.get("token_info") or {}
    refresh = token_info.get("refresh_token") or ""
    twitch_user_id = token_info.get("twitch_user_id") or ""
    if not refresh or not twitch_user_id:
        await update.effective_message.reply_text(t("import_sync_no_refresh", lang))
        imported, skipped, limited, removed_names, new_subs, ask_streamers = await _run_followed_import(
            context.application, user_id, pending["followed"]
        )
        await _deliver_import_result(
            context.application, user_id, lang, imported, skipped, limited, new_subs,
            removed_names=removed_names,
            ask_streamers=ask_streamers,
        )
        return ConversationHandler.END

    db.upsert_twitch_sync(
        owner_id=user_id,
        twitch_user_id=twitch_user_id,
        refresh_token=refresh,
        period_days=days,
        next_sync_at=next_at,
        last_sync_at=now.isoformat(),
    )
    if days > 0:
        from handlers.background_jobs import sync_optional_jobs

        sync_optional_jobs(context.application.job_queue, db)
    await update.effective_message.reply_text(
        t("import_sync_enabled", lang, days=days),
    )
    imported, skipped, limited, removed_names, new_subs, ask_streamers = await _run_followed_import(
        context.application, user_id, pending["followed"], enabled=True
    )
    await _deliver_import_result(
        context.application, user_id, lang, imported, skipped, limited, new_subs,
        removed_names=removed_names,
        ask_streamers=ask_streamers,
    )
    context.user_data.pop("sync_days_mode", None)
    return ConversationHandler.END


async def open_sync_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not await prem.has_feature(context.bot, db, user_id, "twitch_sync"):
        from premium_handlers import open_premium_intent_screen

        await update.effective_message.reply_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await open_premium_intent_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="sync_settings",
            feature="twitch_sync",
        )
        return
    sync = db.get_twitch_sync(user_id)
    if not sync or sync.period_days <= 0:
        await update.effective_message.reply_text(
            t("sync_menu_off", lang),
            reply_markup=_settings_inline(lang, db, user_id),
        )
        return
    await update.effective_message.reply_text(
        t(
            "sync_menu_on",
            lang,
            days=sync.period_days,
            next_at=_format_sync_next(sync.next_sync_at),
        ),
        reply_markup=sync_settings_keyboard(lang),
    )


async def on_sync_disable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.delete_twitch_sync(user_id)
    await query.edit_message_text(t("sync_disabled", lang))


async def on_sync_change_period(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not db.get_twitch_sync(user_id):
        await query.edit_message_text(t("sync_menu_off", lang))
        return ConversationHandler.END
    context.user_data["sync_days_mode"] = "settings"
    await query.edit_message_text(t("sync_change_period", lang))
    await context.bot.send_message(
        user_id,
        t("import_sync_days_prompt", lang),
        reply_markup=_wizard(lang, back=False),
    )
    return _sub_states()["SYNC_DAYS"]


async def _sync_owner_follows(
    application: Application,
    row: TwitchSync,
    *,
    advance_schedule: bool = True,
) -> tuple[int, int, int, list[str], list[dict[str, str]]] | None:
    """Run one follow sync. Returns (imported, skipped, limited, removed_names, ask) or None on auth failure."""
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    db: Database = application.bot_data["db"]
    if not prem.has_feature_sync(db, row.owner_id, "twitch_sync"):
        logger.info("Skipping Twitch sync for owner %s: no twitch_sync feature", row.owner_id)
        return 0, 0, 0, [], []
    if not row.refresh_token:
        from oauth_tokens import request_twitch_reauth

        await request_twitch_reauth(
            application, row.owner_id, reason="twitch_sync_empty_token"
        )
        return None
    twitch: TwitchClient = application.bot_data["twitch"]
    lang = db.get_user_locale(row.owner_id) or DEFAULT_LOCALE
    now = datetime.now(timezone.utc)
    try:
        token_data = await asyncio.to_thread(
            twitch.refresh_user_token, row.refresh_token
        )
        access = token_data.get("access_token") or ""
        refresh = token_data.get("refresh_token") or row.refresh_token
        followed = await asyncio.to_thread(
            twitch.get_followed_channels, access, row.twitch_user_id
        )
    except Exception:
        logger.exception("Twitch sync failed for owner %s", row.owner_id)
        from oauth_tokens import request_twitch_reauth

        await request_twitch_reauth(
            application, row.owner_id, reason="twitch_sync"
        )
        return None

    imported, skipped, limited, removed_names, _new, ask_streamers = import_followed_as_subscriptions(
        db,
        row.owner_id,
        followed,
        template=t("import_default_template", lang),
        limit=MAX_SUBSCRIPTIONS_PER_OWNER,
        prune_missing=True,
        enabled=True,
        is_demo=demo_mode.is_active(row.owner_id),
        delete_to_cart=_deleted_subscriptions_cart_enabled(db, row.owner_id),
    )
    if advance_schedule and row.period_days > 0:
        next_at = _next_sync_iso(row.period_days, from_dt=now)
    else:
        next_at = row.next_sync_at
    db.update_twitch_sync_tokens(
        row.owner_id,
        refresh,
        last_sync_at=now.isoformat(),
        next_sync_at=next_at,
    )
    return imported, skipped, limited, removed_names, ask_streamers


def _sync_result_notes(
    lang: str, *, limited: int, removed_names: list[str]
) -> tuple[str, str]:
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    limit_note = ""
    if limited:
        limit_note = t(
            "import_limit_note",
            lang,
            limit=MAX_SUBSCRIPTIONS_PER_OWNER,
            limited=limited,
        )
    removed_note = ""
    if removed_names:
        removed_note = t(
            "import_removed_note", lang, list=", ".join(removed_names)
        )
    return limit_note, removed_note


async def sync_twitch_follows(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic job: sync Twitch follows; new channels are enabled by default."""
    db: Database = context.application.bot_data["db"]
    now = datetime.now(timezone.utc)
    due = db.get_due_twitch_syncs(now.isoformat())
    for row in due:
        if row.period_days <= 0:
            continue
        result = await _sync_owner_follows(context.application, row)
        if result is None:
            continue
        imported, skipped, limited, removed_names, ask_streamers = result
        lang = db.get_user_locale(row.owner_id) or DEFAULT_LOCALE
        notify = (
            db.get_receive_sync_updates(row.owner_id)
            or limited > 0
            or bool(removed_names)
        )
        if (
            notify
            and (imported or limited or removed_names)
            and not _user_notifications_paused(db, row.owner_id)
        ):
            limit_note, removed_note = _sync_result_notes(
                lang, limited=limited, removed_names=removed_names
            )
            try:
                await context.bot.send_message(
                    row.owner_id,
                    t(
                        "sync_job_done",
                        lang,
                        imported=imported,
                        skipped=skipped,
                        limit_note=limit_note,
                        removed_note=removed_note,
                    ),
                    reply_markup=_menu(lang, row.owner_id),
                )
            except Exception:
                logger.exception(
                    "Cannot notify owner %s about sync result", row.owner_id
                )
        try:
            await _ask_sync_unfollow_if_needed(
                context.application, row.owner_id, lang, ask_streamers
            )
        except Exception:
            logger.exception(
                "Cannot ask owner %s about unfollowed alerts", row.owner_id
            )
    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(context.application.job_queue, db)


async def on_sync_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    sync = db.get_twitch_sync(user_id)
    if not sync or sync.period_days <= 0:
        await query.edit_message_text(t("sync_menu_off", lang))
        return
    async with request_progress(context.bot, user_id, lang):
        result = await _sync_owner_follows(
            context.application, sync, advance_schedule=True
        )
    if result is None:
        return
    imported, skipped, limited, removed_names, ask_streamers = result
    limit_note, removed_note = _sync_result_notes(
        lang, limited=limited, removed_names=removed_names
    )
    if imported or limited or removed_names:
        text = t(
            "sync_now_ok",
            lang,
            imported=imported,
            skipped=skipped,
            limit_note=limit_note,
            removed_note=removed_note,
        )
    else:
        text = t("sync_now_none", lang)
    await context.bot.send_message(
        user_id,
        text,
        reply_markup=_settings_inline(lang, db, user_id),
    )
    await _ask_sync_unfollow_if_needed(
        context.application, user_id, lang, ask_streamers
    )


async def _refresh_import_result_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    owner_id: int,
    lang: str,
) -> None:
    query = update.callback_query
    db: Database = context.application.bot_data["db"]
    state = (context.application.bot_data.get("import_result_state") or {}).get(owner_id)
    if not state:
        return
    header = str(state.get("header") or "")
    sub_ids = [int(i) for i in (state.get("sub_ids") or [])]
    subs = [
        s
        for sid in sub_ids
        if (s := db.get_subscription(sid, owner_id)) is not None
        and _sub_in_current_mode(s, owner_id)
    ]
    if not subs:
        return
    free_limit: int | None = None
    demo = demo_mode.is_active(owner_id)
    slots = prem.active_subscription_slots(db, owner_id, demo=demo)
    if not slots.unlimited:
        free_limit = prem.free_active_limit()
    markup = _import_result_keyboard(lang, subs, free_active_limit=free_limit)
    try:
        await query.edit_message_text(
            header,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def on_import_enable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Enable one imported (paused) subscription from the import-result screen."""
    query = update.callback_query
    # Answer before any free-chat / premium awaits — Telegram expires callback ids ~30s.
    try:
        await query.answer()
    except BadRequest:
        return
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    owner_id = query.from_user.id
    sub = db.get_subscription_by_id(sub_id)
    if (
        sub is None
        or sub.owner_id != owner_id
        or not _sub_in_current_mode(sub, owner_id)
    ):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if sub.enabled:
        await _refresh_import_result_message(update, context, owner_id, lang)
        return
    if getattr(sub, "trial_paused", False):
        if not await prem.has_premium(context.bot, db, owner_id):
            from premium_handlers import send_premium_screen

            await query.edit_message_text(t("premium_trial_paused_enable", lang))
            await send_premium_screen(
                context.bot,
                owner_id,
                lang,
                db,
                update=update,
                context=context,
                source="enable_sub",
                feature="trial_paused",
            )
            return
    if not await prem.alert_type_entitled(context.bot, db, owner_id, sub):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t(
                "premium_enable_need_feature",
                lang,
                feature=t(prem.feature_label_key("alert_types"), lang),
            )
        )
        await send_premium_screen(
            context.bot,
            owner_id,
            lang,
            db,
            update=update,
            context=context,
            source="enable_sub",
            feature="alert_types",
        )
        return
    if not await prem.can_enable_more_async(
        context.bot, db, owner_id, twitch_username=sub.twitch_username
    ):
        from premium_handlers import (
            send_premium_screen,
            user_needs_early_premium_soft,
        )

        await query.edit_message_text(
            t("premium_active_limit", lang, limit=prem.free_active_limit())
        )
        if not user_needs_early_premium_soft(db, owner_id):
            await send_premium_screen(
                context.bot,
                owner_id,
                lang,
                db,
                update=update,
                context=context,
                source="enable_sub",
                feature="active_limit",
            )
        return
    new_state = db.toggle_subscription(sub_id, owner_id)
    if new_state is None:
        await query.edit_message_text(t("sub_not_found", lang))
        return
    await _refresh_import_result_message(update, context, owner_id, lang)


async def on_enable_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    db: Database = context.application.bot_data["db"]
    demo = demo_mode.is_active(owner_id)
    slots = prem.active_subscription_slots(db, owner_id, demo=demo)
    remaining = None if slots.unlimited else slots.remaining
    count = 0
    for s in _subs_for_owner(db, owner_id):
        if s.enabled or getattr(s, "trial_paused", False):
            continue
        if getattr(s, "wizard_draft", False):
            continue
        if not s.destination_ready():
            continue
        if not await prem.alert_type_entitled(context.bot, db, owner_id, s):
            continue
        promo = prem.is_promo_channel(s.twitch_username, db)
        if not promo and remaining is not None:
            if remaining <= 0:
                continue
        if not db.toggle_subscription(s.id, owner_id):
            continue
        count += 1
        if not promo and remaining is not None:
            remaining -= 1
    if not count:
        paused = [
            s
            for s in _subs_for_owner(db, owner_id)
            if not s.enabled
            and not getattr(s, "trial_paused", False)
            and not getattr(s, "wizard_draft", False)
            and s.destination_ready()
        ]
        entitled_paused = False
        for s in paused:
            if await prem.alert_type_entitled(context.bot, db, owner_id, s):
                entitled_paused = True
                break
        if paused and not entitled_paused:
            from premium_handlers import send_premium_screen

            await query.edit_message_text(
                t(
                    "premium_enable_need_feature",
                    lang,
                    feature=t(prem.feature_label_key("alert_types"), lang),
                )
            )
            await send_premium_screen(
                context.bot,
                owner_id,
                lang,
                db,
                update=update,
                context=context,
                source="enable_all",
                feature="alert_types",
            )
            return
        if paused and remaining is not None and remaining <= 0:
            from premium_handlers import (
                send_premium_screen,
                user_needs_early_premium_soft,
            )

            await query.edit_message_text(
                t("premium_active_limit", lang, limit=prem.free_active_limit())
            )
            # First-day users without alerts: explain the free cap without paywall dump.
            if not user_needs_early_premium_soft(db, owner_id):
                await send_premium_screen(
                    context.bot,
                    owner_id,
                    lang,
                    db,
                    update=update,
                    context=context,
                    source="enable_all",
                    feature="active_limit",
                )
            return
        await query.edit_message_text(t("enable_all_none", lang))
        return
    if not slots.unlimited:
        still_paused = sum(
            1
            for s in _subs_for_owner(db, owner_id)
            if not s.enabled
            and not getattr(s, "trial_paused", False)
            and not getattr(s, "wizard_draft", False)
            and not prem.is_promo_channel(s.twitch_username, db)
        )
        if still_paused > 0:
            await query.edit_message_text(
                t(
                    "enable_all_partial",
                    lang,
                    count=count,
                    limit=prem.free_active_limit(),
                    remaining=still_paused,
                )
            )
            return
    await query.edit_message_text(t("enable_all_done", lang, count=count))


async def on_edit_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from telegram.ext import ConversationHandler

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or not _sub_in_current_mode(sub, query.from_user.id):
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    if is_drops_sub(sub):
        from handlers.drops import drops_configure_block_reason

        block = await drops_configure_block_reason(
            context.bot, db, query.from_user.id
        )
        if block:
            await query.edit_message_text(t(block, lang))
            return ConversationHandler.END
        context.user_data.clear()
        context.user_data["edit_sub_id"] = sub_id
        context.user_data["edit_game_cooldown"] = True
        context.user_data["wizard_edit"] = True
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("edit_game_cooldown_prompt", lang),
            reply_markup=_wizard(lang, back=False),
        )
        return _sub_states()["EDIT_REPEAT"]
    if is_release_watch_sub(sub):
        from handlers.release_watch import edit_release_options_keyboard
        from db.models import parse_release_watch_prefs

        prefs = parse_release_watch_prefs(sub.release_watch_prefs)
        if not prefs:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        await query.edit_message_text(
            t(
                "edit_release_menu",
                lang,
                game=html.escape(prefs.game_name),
                days=prefs.days_before,
            ),
            reply_markup=edit_release_options_keyboard(
                sub_id, lang, date_unknown=prefs.date_unknown
            ),
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END
    if is_giveaway_watch_sub(sub):
        from handlers.giveaway_watch import (
            edit_giveaway_watch_options_keyboard,
            giveaways_feature_available,
        )
        from db.models import parse_giveaway_watch_prefs

        if not giveaways_feature_available(db, query.from_user.id):
            await query.edit_message_text(t("giveaways_beta_required", lang))
            return ConversationHandler.END
        prefs = parse_giveaway_watch_prefs(sub.giveaway_watch_prefs)
        if not prefs:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        cut = prefs.deal_cut_min
        discount = (
            t("giveaways_hub_discount", lang, cut=int(cut))
            if cut is not None and 0 <= int(cut) <= 99
            else t("giveaways_hub_discount_off", lang)
        )
        await query.edit_message_text(
            t(
                "edit_giveaway_watch_menu",
                lang,
                game=html.escape(prefs.game_name),
                discount=discount,
            ),
            reply_markup=edit_giveaway_watch_options_keyboard(sub_id, lang),
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END
    if is_category_watch_sub(sub):
        context.user_data.clear()
        prefs = parse_category_watch_prefs(sub.category_watch_prefs)
        if not prefs:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        await query.edit_message_text(
            _edit_game_menu_text(lang, db, query.from_user.id, sub, prefs),
            reply_markup=_edit_game_options_for_sub(sub, lang, prefs),
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END
    context.user_data.pop("edit_game_cooldown", None)
    context.user_data["edit_section"] = "root"
    sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
    show_adv = await prem.advanced_mode_on(
        context.bot, db, query.from_user.id, channel=sub.twitch_username
    )
    if not show_adv:
        from custom_buttons import parse_custom_buttons

        reset_fields = {
            "ignore_keywords": "",
            "use_global_ignore": False,
            "category_filter": "",
            "delay_minutes": 0,
            "suppress_repeat_minutes": 0,
            "attach_chat_button": False,
            "attach_live_remind_button": False,
            "notify_on_schedule_cancel": False,
            "schedule_cancel_template": "",
            "custom_buttons": "[]",
            "delete_previous": False,
            "notify_delete_fail": False,
            "delete_other_alerts": False,
            "pin_message": False,
        }
        needs_reset = (
            bool(sub.ignore_keywords.strip())
            or sub.use_global_ignore
            or has_category_filter(sub)
            or sub.delay_minutes > 0
            or sub.suppress_repeat_minutes > 0
            or bool(getattr(sub, "attach_live_remind_button", False))
            or (
                bool(getattr(sub, "notify_on_schedule_cancel", False))
                and bool((getattr(sub, "schedule_cancel_template", "") or "").strip())
            )
            or bool(parse_custom_buttons(getattr(sub, "custom_buttons", None)))
            or sub.delete_previous
            or sub.notify_delete_fail
            or sub.delete_other_alerts
            or bool(getattr(sub, "pin_message", False))
        )
        if needs_reset:
            db.update_subscription(sub_id, query.from_user.id, **reset_fields)
            sub = db.get_subscription(sub_id, query.from_user.id) or sub
    await query.edit_message_text(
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
    return ConversationHandler.END


async def on_edit_section(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = (query.data or "").split(":")
    sub_id = int(parts[1])
    section = parts[2] if len(parts) > 2 else "root"
    if section not in ("root", "message", "when", "look", "other"):
        section = "root"
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or not _sub_in_current_mode(sub, query.from_user.id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    context.user_data["edit_section"] = section
    from handlers.wizard import DEST_EDIT_SNAPSHOT

    # Leaving the section nav (e.g. Back from «Куда отправлять») ends the
    # dest-edit attempt — drop its restore snapshot so /cancel stays clean.
    context.user_data.pop(DEST_EDIT_SNAPSHOT, None)
    show_adv = await prem.advanced_mode_on(
        context.bot, db, query.from_user.id, channel=sub.twitch_username
    )
    await query.edit_message_text(
        _edit_menu_text(
            lang,
            sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
            username=sub.twitch_username,
            show_advanced=show_adv,
            section=section,
        ),
        reply_markup=_edit_options_for_sub(
            sub, lang, show_advanced=show_adv, db=db, section=section
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


def _edit_game_options_for_sub(
    sub: Subscription, lang: str, prefs: WatchPrefs
) -> InlineKeyboardMarkup:
    from handlers.watch import _watch_viewers_label

    tags_label = (
        ", ".join(prefs.tags) if prefs.tags else t("watch_tags_label_any", lang)
    )
    return edit_game_options_keyboard(
        sub.id,
        lang,
        tags_label=tags_label,
        viewers_label=_watch_viewers_label(prefs, lang),
        language_label=prefs.language or t("watch_lang_label_any", lang),
        exclude_mature=bool(prefs.exclude_mature),
        delivery_digest=category_watch_is_digest(prefs),
    )


def _edit_game_menu_text(
    lang: str,
    db: Database,
    owner_id: int,
    sub: Subscription,
    prefs: WatchPrefs,
) -> str:
    from handlers.notifications import category_watch_cooldown_minutes
    from handlers.watch import _watch_prefs_summary

    sub_num = _owner_sub_number(db, owner_id, sub.id)
    cd = category_watch_cooldown_minutes(sub)
    cd_line = (
        t("sub_list_game_cooldown_off", lang)
        if cd <= 0
        else t("sub_list_game_cooldown", lang, minutes=cd)
    )
    summary = f"{_watch_prefs_summary(prefs, lang)}\n{cd_line}"
    return t(
        "edit_game_menu",
        lang,
        sub_id=sub_num,
        username=html.escape(sub.twitch_username),
        summary=summary,
    )


async def _reshow_game_edit_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    sub: Subscription,
    lang: str,
    prefs: WatchPrefs,
) -> None:
    db: Database = context.application.bot_data["db"]
    text = _edit_game_menu_text(lang, db, sub.owner_id, sub, prefs)
    kb = _edit_game_options_for_sub(sub, lang, prefs)
    query = update.callback_query
    if query:
        await query.edit_message_text(
            text, reply_markup=kb, parse_mode=ParseMode.HTML
        )
        return
    await update.effective_message.reply_text(
        text, reply_markup=kb, parse_mode=ParseMode.HTML
    )


async def on_edit_game_mature(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return
    sub_id = int(parts[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or not is_category_watch_sub(sub):
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    prefs = parse_category_watch_prefs(sub.category_watch_prefs)
    if not prefs:
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    await query.answer()
    prefs.exclude_mature = not bool(prefs.exclude_mature)
    db.update_subscription(
        sub_id,
        query.from_user.id,
        category_watch_prefs=dump_category_watch_prefs(prefs),
    )
    sub = db.get_subscription(sub_id, query.from_user.id) or sub
    await _reshow_game_edit_menu(update, context, sub=sub, lang=lang, prefs=prefs)


async def on_edit_game_delivery(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Toggle realtime ↔ hourly digest for a game alert (in-place, like mature)."""
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return
    sub_id = int(parts[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or not is_category_watch_sub(sub):
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    prefs = parse_category_watch_prefs(sub.category_watch_prefs)
    if not prefs:
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    await query.answer()
    prefs.delivery = (
        CATEGORY_WATCH_DELIVERY_REALTIME
        if category_watch_is_digest(prefs)
        else CATEGORY_WATCH_DELIVERY_DIGEST
    )
    db.update_subscription(
        sub_id,
        query.from_user.id,
        category_watch_prefs=dump_category_watch_prefs(prefs),
    )
    from handlers.background_jobs import sync_optional_jobs

    sync_optional_jobs(context.application.job_queue, db)
    sub = db.get_subscription(sub_id, query.from_user.id) or sub
    await _reshow_game_edit_menu(update, context, sub=sub, lang=lang, prefs=prefs)


async def start_edit_game_field(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from telegram.ext import ConversationHandler

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        return ConversationHandler.END
    sub_id = int(parts[1])
    field = parts[2]
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub or not is_category_watch_sub(sub):
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    prefs = parse_category_watch_prefs(sub.category_watch_prefs)
    if not prefs:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END

    context.user_data.clear()
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["edit_game_field"] = field
    context.user_data["wizard_edit"] = True
    if field == "cooldown":
        context.user_data["edit_game_cooldown"] = True
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("edit_game_cooldown_prompt", lang),
            reply_markup=_wizard(lang, back=False),
        )
        return _sub_states()["EDIT_REPEAT"]
    if field == "tags":
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("watch_tags_prompt", lang),
            reply_markup=watch_tags_keyboard(lang, show_nav=False),
            parse_mode=ParseMode.HTML,
        )
        await _pulse_wizard_keyboard(context.bot, reply_chat_id(update), lang, back=False, user_id=update.effective_user.id)
        return _sub_states()["EDIT_REPEAT"]
    if field == "viewers":
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("watch_viewers_prompt", lang),
            reply_markup=watch_viewers_keyboard(lang, show_nav=False),
            parse_mode=ParseMode.HTML,
        )
        await _pulse_wizard_keyboard(context.bot, reply_chat_id(update), lang, back=False, user_id=update.effective_user.id)
        return _sub_states()["EDIT_REPEAT"]
    if field == "language":
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("watch_lang_prompt", lang),
            reply_markup=watch_lang_keyboard(lang, show_nav=False),
        )
        await _pulse_wizard_keyboard(context.bot, reply_chat_id(update), lang, back=False, user_id=update.effective_user.id)
        return _sub_states()["EDIT_REPEAT"]
    return ConversationHandler.END


async def _finish_edit_game_prefs(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    prefs: WatchPrefs,
) -> int:
    from telegram.ext import ConversationHandler

    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if not db.update_subscription(
        int(sub_id),
        owner_id,
        category_watch_prefs=dump_category_watch_prefs(prefs),
    ):
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END
    sub = db.get_subscription(int(sub_id), owner_id)
    context.user_data.clear()
    if not sub:
        await update.effective_message.reply_text(t("sub_not_found", lang))
        return ConversationHandler.END
    await _reshow_game_edit_menu(update, context, sub=sub, lang=lang, prefs=prefs)
    return ConversationHandler.END


async def receive_edit_game_tags_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _sub_states()["EDIT_REPEAT"]
    tags = normalize_watch_tags(raw, limit=10)
    if not tags:
        await update.effective_message.reply_text(
            t("watch_tags_bad", lang),
            reply_markup=watch_tags_keyboard(lang, show_nav=False),
            parse_mode=ParseMode.HTML,
        )
        return _sub_states()["EDIT_REPEAT"]
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(int(sub_id), update.effective_user.id)
    prefs = parse_category_watch_prefs(sub.category_watch_prefs) if sub else None
    if not prefs:
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    prefs.tags = tags
    return await _finish_edit_game_prefs(update, context, prefs=prefs)


async def receive_edit_game_tags_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    if query.data != "watch_tags:skip":
        return _sub_states()["EDIT_REPEAT"]
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(int(sub_id), query.from_user.id)
    prefs = parse_category_watch_prefs(sub.category_watch_prefs) if sub else None
    if not prefs:
        await query.edit_message_text(t("sub_not_found", lang))
        context.user_data.clear()
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    prefs.tags = []
    try:
        await query.edit_message_reply_markup(None)
    except BadRequest:
        pass
    return await _finish_edit_game_prefs(update, context, prefs=prefs)


async def receive_edit_game_viewers_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.watch import _parse_watch_viewers

    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _sub_states()["EDIT_REPEAT"]
    parsed = _parse_watch_viewers(raw)
    if parsed is None:
        await update.effective_message.reply_text(
            t("watch_viewers_bad", lang),
            reply_markup=watch_viewers_keyboard(lang, show_nav=False),
            parse_mode=ParseMode.HTML,
        )
        return _sub_states()["EDIT_REPEAT"]
    lo, hi = parsed
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(int(sub_id), update.effective_user.id)
    prefs = parse_category_watch_prefs(sub.category_watch_prefs) if sub else None
    if not prefs:
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    prefs.min_viewers = lo
    prefs.max_viewers = hi
    return await _finish_edit_game_prefs(update, context, prefs=prefs)


async def receive_edit_game_viewers_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    if query.data != "watch_viewers:any":
        return _sub_states()["EDIT_REPEAT"]
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(int(sub_id), query.from_user.id)
    prefs = parse_category_watch_prefs(sub.category_watch_prefs) if sub else None
    if not prefs:
        await query.edit_message_text(t("sub_not_found", lang))
        context.user_data.clear()
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    prefs.min_viewers = 0
    prefs.max_viewers = None
    try:
        await query.edit_message_reply_markup(None)
    except BadRequest:
        pass
    return await _finish_edit_game_prefs(update, context, prefs=prefs)


async def receive_edit_game_language_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    data = query.data or ""
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(int(sub_id), query.from_user.id)
    prefs = parse_category_watch_prefs(sub.category_watch_prefs) if sub else None
    if not prefs:
        await query.edit_message_text(t("sub_not_found", lang))
        context.user_data.clear()
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    if data == "watch_lang:any":
        prefs.language = None
        context.user_data.pop("edit_game_lang_other", None)
        try:
            await query.edit_message_reply_markup(None)
        except BadRequest:
            pass
        return await _finish_edit_game_prefs(update, context, prefs=prefs)
    if data in ("watch_lang:ru", "watch_lang:en"):
        prefs.language = data.rsplit(":", 1)[1]
        context.user_data.pop("edit_game_lang_other", None)
        try:
            await query.edit_message_reply_markup(None)
        except BadRequest:
            pass
        return await _finish_edit_game_prefs(update, context, prefs=prefs)
    if data == "watch_lang:other":
        context.user_data["edit_game_lang_other"] = True
        await query.edit_message_text(t("watch_lang_other_prompt", lang))
        return _sub_states()["EDIT_REPEAT"]
    return _sub_states()["EDIT_REPEAT"]


async def receive_edit_game_language_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import re

    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _sub_states()["EDIT_REPEAT"]
    if not context.user_data.get("edit_game_lang_other"):
        await update.effective_message.reply_text(
            t("watch_lang_prompt", lang),
            reply_markup=watch_lang_keyboard(lang, show_nav=False),
        )
        return _sub_states()["EDIT_REPEAT"]
    code = raw.lower()
    if not re.compile(r"^[a-zA-Z]{2}$").match(code):
        await update.effective_message.reply_text(t("watch_lang_bad", lang))
        return _sub_states()["EDIT_REPEAT"]
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(int(sub_id), update.effective_user.id)
    prefs = parse_category_watch_prefs(sub.category_watch_prefs) if sub else None
    if not prefs:
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        from telegram.ext import ConversationHandler

        return ConversationHandler.END
    prefs.language = code
    context.user_data.pop("edit_game_lang_other", None)
    return await _finish_edit_game_prefs(update, context, prefs=prefs)


async def receive_edit_game_cooldown(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from telegram.ext import ConversationHandler

    from handlers.notifications import (
        CATEGORY_WATCH_COOLDOWN_MINUTES_MAX,
        apply_category_watch_cooldown,
    )

    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        return ConversationHandler.END

    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _sub_states()["EDIT_REPEAT"]
    if not raw.isdigit():
        await update.effective_message.reply_text(
            t("edit_game_cooldown_invalid", lang)
        )
        return _sub_states()["EDIT_REPEAT"]
    minutes = int(raw)
    if minutes != 0 and minutes > CATEGORY_WATCH_COOLDOWN_MINUTES_MAX:
        await update.effective_message.reply_text(
            t("edit_game_cooldown_invalid", lang)
        )
        return _sub_states()["EDIT_REPEAT"]

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    sub = db.get_subscription(int(sub_id), owner_id)
    if not sub or not (is_category_watch_sub(sub) or is_drops_sub(sub)):
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, int(sub_id))
    if not db.update_subscription(
        int(sub_id), owner_id, suppress_repeat_minutes=minutes
    ):
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END
    # Start/clear mute immediately so a VPS restart cannot leave a stale window.
    sub = db.get_subscription(int(sub_id), owner_id) or sub
    apply_category_watch_cooldown(db, sub)
    context.user_data.clear()
    if is_category_watch_sub(sub):
        prefs = parse_category_watch_prefs(sub.category_watch_prefs)
        if prefs:
            await _reshow_game_edit_menu(
                update, context, sub=sub, lang=lang, prefs=prefs
            )
            return ConversationHandler.END
    await update.effective_message.reply_text(
        t("edit_updated", lang, sub_id=sub_num),
        reply_markup=edit_updated_keyboard(int(sub_id), lang),
    )
    return ConversationHandler.END


async def start_manual_template_setup(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Notice button: turn manual template off and open the template step."""
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int((query.data or "").split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    if bool(getattr(sub, "use_stream_defaults", False)):
        await query.answer(t("stream_defaults_locked", lang), show_alert=True)
        return ConversationHandler.END
    db.update_subscription(sub_id, query.from_user.id, manual_template=False)
    return await start_edit_template(update, context)


async def start_edit_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    if context.user_data.get("editing_defaults") or (
        query.data or ""
    ).startswith("defedit:"):
        from stream_alert_defaults import (
            draft_as_subscription,
            ensure_defaults_draft,
        )

        context.user_data["editing_defaults"] = True
        draft = ensure_defaults_draft(context.user_data, db, query.from_user.id)
        sub = draft_as_subscription(draft, owner_id=query.from_user.id)
        sub_id = 0
        sub_num = 0
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if bool(getattr(sub, "use_stream_defaults", False)):
            await query.answer(t("stream_defaults_locked", lang), show_alert=True)
            return ConversationHandler.END
        sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["strip_name_mentions"] = bool(sub.strip_name_mentions)
    context.user_data["manual_template"] = bool(
        getattr(sub, "manual_template", False)
    )
    context.user_data["end_stream_stats"] = bool(
        getattr(sub, "end_stream_stats", False)
    )
    context.user_data["notify_on_end"] = bool(getattr(sub, "notify_on_end", False))
    if context.user_data["notify_on_end"]:
        context.user_data["alert_type"] = "end"
    context.user_data["stream_platform"] = str(
        getattr(sub, "stream_platform", "") or "twitch"
    )
    await query.answer()
    await retire_setup_card(context.bot, query, context)
    await _prompt_edit_template(
        bot=context.bot,
        user_id=query.from_user.id,
        lang=lang,
        sub=sub,
        sub_num=sub_num,
    )
    context.user_data["wizard_back_state"] = _sub_states()["EDIT_TEMPLATE"]
    return _sub_states()["EDIT_TEMPLATE"]


async def start_edit_top_donations(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import donationalerts as da
    from handlers.wizard import _maybe_prompt_donationalerts_oauth

    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
        await query.answer()
        await _maybe_prompt_donationalerts_oauth(
            context.bot, db, query.from_user.id, lang
        )
        context.user_data["edit_sub_id"] = 0
        context.user_data["wizard_edit"] = True
        context.user_data["editing_top_donations_template"] = True
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            reply_chat_id(update),
            t("top_donations_template_prompt", lang),
            reply_markup=_wizard(lang),
        )
        return _sub_states()["EDIT_TEMPLATE"]

    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    if _alert_type_from_sub(sub) != "end" or not beta_features.is_enabled(
        db, query.from_user.id, da.BETA_FEATURE_ID
    ):
        await query.answer(t("top_donations_need_end", lang), show_alert=True)
        return ConversationHandler.END
    await query.answer()
    enabled = not bool(getattr(sub, "top_donations", False))
    if not enabled:
        db.update_subscription(
            sub_id,
            query.from_user.id,
            top_donations=False,
            top_donations_template="",
        )
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=sub.twitch_username
        )
        from bot import _current_edit_section

        section = _current_edit_section(context, "top_donations")
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=sub.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                sub, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END

    tmpl = str(getattr(sub, "top_donations_template", "") or "").strip()
    await _maybe_prompt_donationalerts_oauth(
        context.bot, db, query.from_user.id, lang
    )
    if tmpl:
        db.update_subscription(sub_id, query.from_user.id, top_donations=True)
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=sub.twitch_username
        )
        from bot import _current_edit_section

        section = _current_edit_section(context, "top_donations")
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=sub.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                sub, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END

    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["editing_top_donations_template"] = True
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        query.from_user.id,
        t("top_donations_template_prompt", lang),
        reply_markup=_wizard(lang),
    )
    return _sub_states()["EDIT_TEMPLATE"]


async def start_edit_ignore_keywords(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    if context.user_data.get("editing_defaults") or (
        query.data or ""
    ).startswith("defedit:"):
        from stream_alert_defaults import (
            draft_as_subscription,
            ensure_defaults_draft,
        )

        context.user_data["editing_defaults"] = True
        draft = ensure_defaults_draft(context.user_data, db, query.from_user.id)
        sub = draft_as_subscription(draft, owner_id=query.from_user.id)
        sub_id = 0
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if bool(getattr(sub, "use_stream_defaults", False)):
            await query.answer(t("stream_defaults_locked", lang), show_alert=True)
            return ConversationHandler.END
    if not await prem.has_feature(
        context.bot,
        db,
        query.from_user.id,
        "ignore_keywords",
        channel=sub.twitch_username if sub.twitch_username != "—" else None,
    ):
        from premium_handlers import send_premium_screen

        await query.answer()
        await query.edit_message_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await send_premium_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="edit_ignore",
            feature="ignore_keywords",
        )
        return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["use_global_ignore"] = bool(sub.use_global_ignore)
    context.user_data["ignore_igdb_return"] = "edit"
    has_keywords = bool(sub.ignore_keywords.strip())
    context.user_data["ignore_keywords_as_cancel"] = True
    current = _ignore_keywords_current_label(sub.ignore_keywords, lang)
    if has_keywords:
        current = f"<code>{html.escape(current)}</code>"
    hint = t(
        "edit_ignore_keywords_hint_edit" if has_keywords else "edit_ignore_keywords_hint_empty",
        lang,
    )
    sub_num = (
        0
        if context.user_data.get("editing_defaults")
        else _owner_sub_number(db, query.from_user.id, sub_id)
    )
    from handlers.settings import _igdb_kb_flags

    show_igdb, has_igdb = _igdb_kb_flags(db, query.from_user.id)
    await query.answer()
    await retire_setup_card(context.bot, query, context)
    # Inline only: Cancel under the prompt (always). No reply keyboard / no junk carrier.
    await context.bot.send_message(
        query.from_user.id,
        t(
            "edit_ignore_keywords_prompt",
            lang,
            sub_id=sub_num,
            current=current,
            hint=hint,
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=ignore_keywords_keyboard(
            lang,
            as_cancel=True,
            use_global=bool(sub.use_global_ignore),
            show_igdb=show_igdb,
            has_igdb=has_igdb,
            has_words=has_keywords,
        ),
    )
    return _sub_states()["EDIT_IGNORE_KEYWORDS"]


def _edit_category_filter_current_label(raw: str, lang: str) -> str:
    cats = parse_category_filter(raw)
    if not cats:
        return t("edit_category_filter_none", lang)
    return ", ".join(c["name"] for c in cats)


async def start_edit_category_filter(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if not await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            "category_filter",
            channel=sub.twitch_username,
        ):
            from premium_handlers import send_premium_screen

            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_category_filter",
                feature="category_filter",
            )
            return ConversationHandler.END
    cats = parse_category_filter(getattr(sub, "category_filter", "") or "")
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["category_filter_list"] = cats
    context.user_data["category_filter"] = dump_category_filter(cats)
    context.user_data.pop("catfilt_candidates", None)
    sub_num = (
        0
        if context.user_data.get("editing_defaults")
        else _owner_sub_number(db, query.from_user.id, sub_id)
    )
    current = html.escape(_edit_category_filter_current_label(sub.category_filter, lang))
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        query.from_user.id,
        t(
            "edit_category_filter_prompt",
            lang,
            sub_id=sub_num,
            current=current,
            max=CATEGORY_FILTER_MAX,
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=category_filter_nav_keyboard(lang, has_cats=bool(cats)),
    )
    return _sub_states()["EDIT_CATEGORY_FILTER"]


async def _edit_add_category_filter_cat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    cat: dict,
) -> int:
    cats: list[dict[str, str]] = context.user_data.setdefault(
        "category_filter_list", []
    )
    entry = {"id": str(cat["id"]), "name": str(cat.get("name") or "")}
    if not any(c["id"] == entry["id"] for c in cats):
        if len(cats) >= CATEGORY_FILTER_MAX:
            await update.effective_message.reply_text(
                t("category_filter_full", lang, max=CATEGORY_FILTER_MAX),
                reply_markup=category_filter_nav_keyboard(lang, has_cats=True),
            )
            return _sub_states()["EDIT_CATEGORY_FILTER"]
        cats.append(entry)
    context.user_data.pop("catfilt_candidates", None)
    context.user_data["category_filter"] = dump_category_filter(cats)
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
    return _sub_states()["EDIT_CATEGORY_FILTER"]


async def receive_edit_category_filter_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    if is_menu_button(update.effective_message.text or ""):
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    cats: list[dict[str, str]] = context.user_data.setdefault(
        "category_filter_list", []
    )
    if len(cats) >= CATEGORY_FILTER_MAX:
        await update.effective_message.reply_text(
            t("category_filter_full", lang, max=CATEGORY_FILTER_MAX),
            reply_markup=category_filter_nav_keyboard(lang, has_cats=True),
        )
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    query = (update.effective_message.text or "").strip()
    if not query:
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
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
        logger.exception("edit category filter search failed")
        await update.effective_message.reply_text(
            t("category_filter_not_found", lang, query=query),
        )
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    candidates = rank_twitch_category_hits(
        raw, query, limit=CATEGORY_SEARCH_LIMIT
    )
    if not candidates:
        await update.effective_message.reply_text(
            t("category_filter_not_found", lang, query=query),
        )
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    if len(candidates) == 1:
        return await _edit_add_category_filter_cat(
            update, context, lang, candidates[0]
        )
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
    return _sub_states()["EDIT_CATEGORY_FILTER"]


async def receive_edit_category_filter_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    data = query.data or ""
    db: Database = context.application.bot_data["db"]
    user_id = query.from_user.id
    sub_id = context.user_data.get("edit_sub_id")
    editing_defaults = bool(context.user_data.get("editing_defaults"))
    if data == "catfilt:cancel":
        if editing_defaults:
            from stream_alert_defaults import keep_defaults_editor_state
            from handlers.stream_defaults import show_defaults_editor

            kept = keep_defaults_editor_state(context.user_data)
            context.user_data.clear()
            context.user_data.update(kept)
            context.user_data["editing_defaults"] = True
            await retire_setup_card(context.bot, query, context)
            await show_defaults_editor(update, context)
            return ConversationHandler.END
        context.user_data.clear()
        await query.edit_message_text(t("cancelled", lang))
        return ConversationHandler.END
    if data == "catfilt:back":
        return await receive_edit_nav_back(update, context)
    if data == "catfilt:clear":
        context.user_data["category_filter_list"] = []
        context.user_data["category_filter"] = ""
        context.user_data.pop("catfilt_candidates", None)
        context.user_data.pop("catfilt_companies", None)
        context.user_data.pop("catfilt_search_page", None)
        if editing_defaults:
            from stream_alert_defaults import update_defaults_draft
            from handlers.stream_defaults import reshow_defaults_after_edit

            update_defaults_draft(context.user_data, category_filter="")
            await query.edit_message_text(t("edit_category_filter_cleared", lang))
            return await reshow_defaults_after_edit(update, context, lang)
        if sub_id:
            db.update_subscription(int(sub_id), user_id, category_filter="")
        await query.edit_message_text(t("edit_category_filter_cleared", lang))
        context.user_data.clear()
        return ConversationHandler.END
    if data == "catfilt:done":
        cats = list(context.user_data.get("category_filter_list") or [])
        raw = dump_category_filter(cats)
        if editing_defaults:
            from stream_alert_defaults import update_defaults_draft
            from handlers.stream_defaults import reshow_defaults_after_edit

            update_defaults_draft(context.user_data, category_filter=raw)
            try:
                await query.edit_message_text(
                    t("edit_category_filter_cleared", lang)
                    if not cats
                    else t("edit_category_filter_saved", lang)
                )
            except BadRequest:
                pass
            return await reshow_defaults_after_edit(update, context, lang)
        if sub_id:
            db.update_subscription(int(sub_id), user_id, category_filter=raw)
        try:
            await query.edit_message_text(
                t("edit_category_filter_cleared", lang)
                if not cats
                else t("edit_category_filter_saved", lang)
            )
        except BadRequest:
            pass
        context.user_data.clear()
        return ConversationHandler.END
    if data == "catfilt:page:noop":
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    if data.startswith("catfilt:page:"):
        try:
            page = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return _sub_states()["EDIT_CATEGORY_FILTER"]
        candidates = list(context.user_data.get("catfilt_candidates") or [])
        if not candidates:
            return _sub_states()["EDIT_CATEGORY_FILTER"]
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
        return _sub_states()["EDIT_CATEGORY_FILTER"]
    if data.startswith("catfilt:pick:"):
        try:
            idx = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return _sub_states()["EDIT_CATEGORY_FILTER"]
        candidates = list(context.user_data.get("catfilt_candidates") or [])
        if idx < 0 or idx >= len(candidates):
            return _sub_states()["EDIT_CATEGORY_FILTER"]
        return await _edit_add_category_filter_cat(
            update, context, lang, candidates[idx]
        )
    return _sub_states()["EDIT_CATEGORY_FILTER"]


async def receive_edit_nav_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """«Назад» on edit sub-step prompts → subscription edit menu."""
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    user_id = query.from_user.id
    if context.user_data.get("edit_game_cooldown") or context.user_data.get(
        "edit_game_field"
    ):
        # Game/drops/release editors share EDIT_REPEAT — no stream edit menu.
        return ConversationHandler.END
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import keep_defaults_editor_state
        from handlers.stream_defaults import show_defaults_editor

        kept = keep_defaults_editor_state(context.user_data)
        context.user_data.clear()
        context.user_data.update(kept)
        context.user_data["editing_defaults"] = True
        await retire_setup_card(context.bot, query, context)
        await show_defaults_editor(update, context)
        return ConversationHandler.END
    sub_id = context.user_data.get("edit_sub_id")
    section = str(context.user_data.get("edit_section") or "root")
    context.user_data.clear()
    context.user_data["edit_section"] = section
    sub = db.get_subscription(int(sub_id), user_id) if sub_id else None
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    show_adv = await prem.advanced_mode_on(
        context.bot, db, user_id, channel=sub.twitch_username
    )
    await query.edit_message_text(
        _edit_menu_text(
            lang,
            sub_id=_owner_sub_number(db, user_id, int(sub_id)),
            username=sub.twitch_username,
            show_advanced=show_adv,
            section=section,
        ),
        reply_markup=_edit_options_for_sub(
            sub, lang, show_advanced=show_adv, db=db, section=section
        ),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return ConversationHandler.END


async def start_edit_custom_buttons(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.custom_buttons_ui import (
        maybe_entitled_custom_buttons,
        show_custom_buttons_screen,
        _set_ud_buttons,
    )
    import custom_buttons as cbtn

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if not await maybe_entitled_custom_buttons(
            context.bot, db, query.from_user.id, channel=sub.twitch_username
        ):
            import beta as beta_features
            from premium_handlers import send_premium_screen

            if not beta_features.is_enabled(
                db, query.from_user.id, cbtn.BETA_FEATURE_ID
            ):
                await query.edit_message_text(t("custom_buttons_beta_required", lang))
                return ConversationHandler.END
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot, query.from_user.id, lang, db, update=update
            )
            return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data.pop("cbtn_awaiting", None)
    context.user_data.pop("cbtn_edit_index", None)
    _set_ud_buttons(context, cbtn.parse_custom_buttons(sub.custom_buttons))
    await retire_setup_card(context.bot, query, context)
    return await show_custom_buttons_screen(
        update,
        context,
        lang,
        state=_sub_states()["EDIT_CUSTOM_BUTTONS"],
        show_skip=False,
        show_back=False,
    )


async def receive_edit_custom_buttons_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.custom_buttons_ui import (
        receive_custom_buttons_callback,
        _ud_buttons,
        _set_ud_buttons,
    )
    from handlers.wizard import cancel
    import custom_buttons as cbtn

    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    sub_id = int(context.user_data.get("edit_sub_id") or 0)
    owner_id = query.from_user.id
    editing_defaults = bool(context.user_data.get("editing_defaults"))

    def _persist(_ctx: ContextTypes.DEFAULT_TYPE) -> None:
        dump = cbtn.dump_custom_buttons(_ud_buttons(_ctx))
        kwargs: dict = {"custom_buttons": dump}
        if editing_defaults:
            from stream_alert_defaults import (
                ensure_defaults_draft,
                update_defaults_draft,
            )

            draft = ensure_defaults_draft(_ctx.user_data, db, owner_id)
            if (
                dump == "[]"
                and not draft.get("attach_live_remind_button")
            ):
                kwargs["button_style"] = ""
            update_defaults_draft(_ctx.user_data, **kwargs)
            _set_ud_buttons(_ctx, cbtn.parse_custom_buttons(dump))
            return
        sub_now = db.get_subscription(sub_id, owner_id)
        if (
            dump == "[]"
            and sub_now
            and not getattr(sub_now, "attach_live_remind_button", False)
        ):
            kwargs["button_style"] = ""
        db.update_subscription(sub_id, owner_id, **kwargs)
        _set_ud_buttons(_ctx, cbtn.parse_custom_buttons(dump))

    async def _done(upd, ctx, lang_done):
        _persist(ctx)
        if editing_defaults:
            from handlers.stream_defaults import reshow_defaults_after_edit

            await context.bot.send_message(
                reply_chat_id(upd),
                t("custom_buttons_saved", lang_done),
            )
            return await reshow_defaults_after_edit(upd, ctx, lang_done)
        sub = db.get_subscription(sub_id, owner_id)
        if not sub:
            await context.bot.send_message(
                reply_chat_id(upd), t("sub_not_found", lang_done)
            )
            return ConversationHandler.END
        show_adv = await prem.advanced_mode_on(
            context.bot, db, owner_id, channel=sub.twitch_username
        )
        await context.bot.send_message(
            reply_chat_id(upd),
            t("custom_buttons_saved", lang_done),
        )
        await context.bot.send_message(
            reply_chat_id(upd),
            _edit_menu_text(
                lang_done,
                sub_id=_owner_sub_number(db, owner_id, sub_id),
                username=sub.twitch_username,
                show_advanced=show_adv,
                section="message",
            ),
            reply_markup=_edit_options_for_sub(
                sub, lang_done, show_advanced=show_adv, db=db, section="message"
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END

    return await receive_custom_buttons_callback(
        update,
        context,
        state=_sub_states()["EDIT_CUSTOM_BUTTONS"],
        on_done=_done,
        on_back=None,
        on_cancel=cancel,
        show_skip=False,
        persist=_persist,
    )


async def receive_edit_custom_buttons_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    from handlers.custom_buttons_ui import (
        receive_custom_buttons_text,
        _ud_buttons,
        _set_ud_buttons,
    )
    import custom_buttons as cbtn

    db: Database = context.application.bot_data["db"]
    sub_id = int(context.user_data.get("edit_sub_id") or 0)
    owner_id = update.effective_user.id
    editing_defaults = bool(context.user_data.get("editing_defaults"))

    def _persist(_ctx: ContextTypes.DEFAULT_TYPE) -> None:
        dump = cbtn.dump_custom_buttons(_ud_buttons(_ctx))
        kwargs: dict = {"custom_buttons": dump}
        if editing_defaults:
            from stream_alert_defaults import (
                ensure_defaults_draft,
                update_defaults_draft,
            )

            draft = ensure_defaults_draft(_ctx.user_data, db, owner_id)
            if (
                dump == "[]"
                and not draft.get("attach_live_remind_button")
            ):
                kwargs["button_style"] = ""
            update_defaults_draft(_ctx.user_data, **kwargs)
            _set_ud_buttons(_ctx, cbtn.parse_custom_buttons(dump))
            return
        sub_now = db.get_subscription(sub_id, owner_id)
        if (
            dump == "[]"
            and sub_now
            and not getattr(sub_now, "attach_live_remind_button", False)
        ):
            kwargs["button_style"] = ""
        db.update_subscription(sub_id, owner_id, **kwargs)
        _set_ud_buttons(_ctx, cbtn.parse_custom_buttons(dump))

    return await receive_custom_buttons_text(
        update,
        context,
        state=_sub_states()["EDIT_CUSTOM_BUTTONS"],
        show_skip=False,
        persist=_persist,
    )


async def start_edit_multistream(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import multistream as ms
    from handlers.wizard import _multistream_prompt_text
    from i18n import multistream_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if not sub.notify_on_live or sub.notify_on_end or sub.notify_on_category_change:
            await query.answer()
            return ConversationHandler.END
        if not await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            ms.FEATURE_ID,
            channel=sub.twitch_username,
        ):
            from premium_handlers import send_premium_screen

            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_multistream",
                feature=ms.FEATURE_ID,
            )
            return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    channels = ms.parse_multistream_channels(getattr(sub, "multistream_channels", None))
    context.user_data["multistream_list"] = channels
    context.user_data["multistream_channels"] = ms.dump_multistream_channels(channels)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        query.from_user.id,
        _multistream_prompt_text(context, lang),
        reply_markup=multistream_keyboard(
            lang, has_channels=bool(channels), show_skip=False
        ),
        parse_mode=ParseMode.HTML,
    )
    return _sub_states()["EDIT_MULTISTREAM"]


async def receive_edit_multistream_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import multistream as ms
    from handlers.wizard import _multistream_prompt_text, cancel
    from i18n import multistream_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    db: Database = context.application.bot_data["db"]
    sub_id = int(context.user_data.get("edit_sub_id") or 0)
    owner_id = query.from_user.id
    editing_defaults = bool(context.user_data.get("editing_defaults"))
    action = (query.data or "").split(":")[-1]

    async def _reshow_edit() -> int:
        if editing_defaults:
            from handlers.stream_defaults import reshow_defaults_after_edit

            return await reshow_defaults_after_edit(update, context, lang)
        sub = db.get_subscription(sub_id, owner_id)
        if not sub:
            await context.bot.send_message(
                reply_chat_id(update), t("sub_not_found", lang)
            )
            return ConversationHandler.END
        show_adv = await prem.advanced_mode_on(
            context.bot, db, owner_id, channel=sub.twitch_username
        )
        from bot import _current_edit_section

        section = _current_edit_section(context, "multistream")
        await context.bot.send_message(
            reply_chat_id(update),
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, owner_id, sub_id),
                username=sub.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                sub, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END

    if action == "clear":
        context.user_data["multistream_list"] = []
        context.user_data["multistream_channels"] = "[]"
        if editing_defaults:
            from stream_alert_defaults import update_defaults_draft

            update_defaults_draft(context.user_data, multistream_channels="[]")
        else:
            db.update_subscription(sub_id, owner_id, multistream_channels="[]")
        await query.edit_message_text(t("multistream_cleared", lang))
        await context.bot.send_message(
            reply_chat_id(update),
            _multistream_prompt_text(context, lang),
            reply_markup=multistream_keyboard(
                lang, has_channels=False, show_skip=False
            ),
            parse_mode=ParseMode.HTML,
        )
        return _sub_states()["EDIT_MULTISTREAM"]
    if action in ("done", "skip"):
        channels = context.user_data.get("multistream_list") or []
        dump = ms.dump_multistream_channels(channels)
        if editing_defaults:
            from stream_alert_defaults import update_defaults_draft

            update_defaults_draft(context.user_data, multistream_channels=dump)
        else:
            db.update_subscription(sub_id, owner_id, multistream_channels=dump)
        await query.edit_message_text(
            t("multistream_saved", lang, count=len(channels))
            if channels
            else t("multistream_cleared", lang)
        )
        return await _reshow_edit()
    return _sub_states()["EDIT_MULTISTREAM"]


async def receive_edit_multistream_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    import multistream as ms
    from config import YOUTUBE_API_KEY
    from handlers.wizard import _multistream_prompt_text, cancel
    from i18n import all_btn_texts, multistream_keyboard

    lang = _user_lang(context, update.effective_user.id)
    text = (update.effective_message.text or "").strip()
    if text in all_btn_texts("wizard_cancel"):
        return await cancel(update, context)
    existing = list(context.user_data.get("multistream_list") or [])
    if len(existing) >= ms.MULTISTREAM_MAX:
        await update.effective_message.reply_text(
            t("multistream_full", lang, max=ms.MULTISTREAM_MAX)
        )
        return _sub_states()["EDIT_MULTISTREAM"]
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
        return _sub_states()["EDIT_MULTISTREAM"]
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
            lang, has_channels=bool(existing), show_skip=False
        ),
        parse_mode=ParseMode.HTML,
    )
    return _sub_states()["EDIT_MULTISTREAM"]


async def receive_edit_ignore_keywords(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    text = (update.effective_message.text or "").strip()
    if is_menu_button(text):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _sub_states()["EDIT_IGNORE_KEYWORDS"]

    added = normalize_ignore_keywords(text)
    if not added:
        await update.effective_message.reply_text(t("edit_ignore_keywords_hint_empty", lang))
        return _sub_states()["EDIT_IGNORE_KEYWORDS"]

    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import (
            ensure_defaults_draft,
            update_defaults_draft,
        )
        from handlers.stream_defaults import reshow_defaults_after_edit

        draft = ensure_defaults_draft(context.user_data, db, owner_id)
        keywords = merge_ignore_keywords(str(draft.get("ignore_keywords") or ""), added)
        update_defaults_draft(
            context.user_data,
            ignore_keywords=keywords,
            use_global_ignore=bool(context.user_data.get("use_global_ignore")),
        )
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub = db.get_subscription(sub_id, owner_id)
    if not sub:
        await update.effective_message.reply_text(t("sub_not_found", lang))
        context.user_data.clear()
        return ConversationHandler.END

    keywords = merge_ignore_keywords(sub.ignore_keywords, added)
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not db.update_subscription(
        sub_id,
        owner_id,
        ignore_keywords=keywords,
        use_global_ignore=bool(context.user_data.get("use_global_ignore")),
    ):
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def receive_edit_ignore_keywords_skip(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END

    db: Database = context.application.bot_data["db"]
    owner_id = query.from_user.id
    if context.user_data.get("editing_defaults"):
        from stream_alert_defaults import update_defaults_draft
        from handlers.stream_defaults import reshow_defaults_after_edit

        update_defaults_draft(
            context.user_data,
            ignore_keywords="",
            use_global_ignore=bool(context.user_data.get("use_global_ignore")),
        )
        await retire_setup_card(context.bot, query, context)
        return await reshow_defaults_after_edit(update, context, lang)
    if not sub_id:
        return ConversationHandler.END
    sub_num = _owner_sub_number(db, owner_id, sub_id)
    if not db.update_subscription(
        sub_id,
        owner_id,
        ignore_keywords="",
        use_global_ignore=bool(context.user_data.get("use_global_ignore")),
    ):
        await query.edit_message_text(t("sub_not_found", lang))
    else:
        await retire_setup_card(context.bot, query, context)
        await context.bot.send_message(
            owner_id,
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def start_edit_repeat_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    from stream_alert_defaults import resolve_defaults_edit_target

    defaults_target = resolve_defaults_edit_target(
        context.user_data, db, query.from_user.id, query_data=query.data
    )
    if defaults_target is not None:
        sub, sub_id = defaults_target
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END

        if not await prem.has_feature(
            context.bot, db, query.from_user.id, "repeat", channel=sub.twitch_username
        ):
            from premium_handlers import send_premium_screen

            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_field",
                feature="repeat",
            )
            return ConversationHandler.END

    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data.pop("edit_game_cooldown", None)
    current = _repeat_current_label(
        prem.effective_suppress_repeat_minutes(sub), lang
    )
    sub_num = (
        0
        if context.user_data.get("editing_defaults")
        else _owner_sub_number(db, query.from_user.id, sub_id)
    )
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t("edit_repeat_mute_prompt", lang, sub_id=sub_num, current=current),
        reply_markup=_edit_step_nav(lang),
    )
    return _sub_states()["EDIT_REPEAT"]


async def start_edit_repeats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    import alert_repeats as alert_reps
    from alert_repeats import format_repeat_notify_minutes, parse_repeat_notify_minutes

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    if _alert_type_from_sub(sub) != "live" or not beta_features.is_enabled(
        db, query.from_user.id, alert_reps.BETA_FEATURE_ID
    ):
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    has_adv = await prem.has_feature(
        context.bot,
        db,
        query.from_user.id,
        "advanced_mode",
        channel=sub.twitch_username,
    )
    if not alert_reps.beta_or_advanced_mode(
        db, query.from_user.id, has_advanced_mode=has_adv
    ):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await send_premium_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="edit_field",
            feature="advanced_mode",
        )
        return ConversationHandler.END
    mins = parse_repeat_notify_minutes(getattr(sub, "repeat_notify_minutes", ""))
    current = (
        t("edit_repeats_current_off", lang)
        if not mins
        else t(
            "edit_repeats_current",
            lang,
            minutes=format_repeat_notify_minutes(mins),
        )
    )
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t("edit_repeats_prompt", lang, sub_id=sub_num, current=current),
        reply_markup=_edit_step_nav(lang),
    )
    return _sub_states()["EDIT_REPEATS"]


async def receive_edit_repeats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from alert_repeats import format_repeat_notify_minutes, parse_repeat_notify_minutes

    lang = _user_lang(context, update.effective_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if not sub_id:
        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw):
        await update.effective_message.reply_text(t("finish_setup_first", lang))
        return _sub_states()["EDIT_REPEATS"]
    if raw == "0":
        stored = ""
    else:
        mins = parse_repeat_notify_minutes(raw)
        if not mins:
            await update.effective_message.reply_text(t("repeats_invalid", lang))
            return _sub_states()["EDIT_REPEATS"]
        stored = format_repeat_notify_minutes(mins)
    db: Database = context.application.bot_data["db"]
    owner_id = update.effective_user.id
    sub_num = _owner_sub_number(db, owner_id, int(sub_id))
    if not db.update_subscription(
        int(sub_id), owner_id, repeat_notify_minutes=stored
    ):
        await update.effective_message.reply_text(t("sub_not_found", lang))
    else:
        await update.effective_message.reply_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def start_edit_overlap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Edit path: dedicated overlap screen (description + two checkboxes)."""
    import alert_repeats as alert_reps
    from i18n import overlap_options_keyboard

    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    if context.user_data.get("editing_defaults") or (
        query.data or ""
    ).startswith("defedit:"):
        from stream_alert_defaults import (
            draft_as_subscription,
            ensure_defaults_draft,
        )

        context.user_data["editing_defaults"] = True
        draft = ensure_defaults_draft(context.user_data, db, query.from_user.id)
        sub = draft_as_subscription(draft, owner_id=query.from_user.id)
        sub_id = 0
    else:
        sub = db.get_subscription(sub_id, query.from_user.id)
        if not sub:
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        if bool(getattr(sub, "use_stream_defaults", False)):
            await query.answer(t("stream_defaults_locked", lang), show_alert=True)
            return ConversationHandler.END
        if (
            sub.dest_type == "dm"
            or _alert_type_from_sub(sub) != "live"
            or not beta_features.is_enabled(
                db, query.from_user.id, alert_reps.BETA_FEATURE_ID
            )
        ):
            await query.answer()
            await query.edit_message_text(t("sub_not_found", lang))
            return ConversationHandler.END
        has_adv = await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            "advanced_mode",
            channel=sub.twitch_username,
        )
        if not alert_reps.beta_or_advanced_mode(
            db, query.from_user.id, has_advanced_mode=has_adv
        ):
            from premium_handlers import send_premium_screen

            await query.answer()
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_field",
                feature="advanced_mode",
            )
            return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["wizard_edit"] = True
    context.user_data["adv_want_overlap_block"] = bool(
        getattr(sub, "block_overlap", False)
    )
    context.user_data["adv_want_overlap_block_repeats"] = bool(
        getattr(sub, "block_repeat_when_last", False)
    )
    sub_num = (
        0
        if context.user_data.get("editing_defaults")
        else _owner_sub_number(db, query.from_user.id, sub_id)
    )
    await query.answer()
    await retire_setup_card(context.bot, query, context)
    await context.bot.send_message(
        reply_chat_id(update),
        t("edit_overlap_prompt", lang, sub_id=sub_num),
        reply_markup=overlap_options_keyboard(
            lang,
            block_overlap=bool(context.user_data.get("adv_want_overlap_block")),
            block_repeat_when_last=bool(
                context.user_data.get("adv_want_overlap_block_repeats")
            ),
        ),
    )
    return _sub_states()["EDIT_OVERLAP"]


async def receive_edit_overlap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    from i18n import overlap_options_keyboard

    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = context.user_data.get("edit_sub_id")
    if sub_id is None:
        return ConversationHandler.END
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
        db: Database = context.application.bot_data["db"]
        owner_id = query.from_user.id
        if context.user_data.get("editing_defaults"):
            from stream_alert_defaults import update_defaults_draft
            from handlers.stream_defaults import reshow_defaults_after_edit

            update_defaults_draft(
                context.user_data,
                block_overlap=block,
                block_repeat_when_last=reps,
            )
            await retire_setup_card(context.bot, query, context)
            return await reshow_defaults_after_edit(update, context, lang)
        sub_num = _owner_sub_number(db, owner_id, int(sub_id))
        if not db.update_subscription(
            int(sub_id),
            owner_id,
            block_overlap=block,
            block_repeat_when_last=reps,
        ):
            await query.edit_message_text(t("sub_not_found", lang))
        else:
            await retire_setup_card(context.bot, query, context)
            await context.bot.send_message(
                reply_chat_id(update),
                t("edit_updated", lang, sub_id=sub_num),
                reply_markup=edit_updated_keyboard(sub_id, lang),
            )
        context.user_data.clear()
        return ConversationHandler.END
    else:
        return _sub_states()["EDIT_OVERLAP"]
    await query.edit_message_reply_markup(
        reply_markup=overlap_options_keyboard(
            lang,
            block_overlap=bool(context.user_data.get("adv_want_overlap_block")),
            block_repeat_when_last=bool(
                context.user_data.get("adv_want_overlap_block_repeats")
            ),
        )
    )
    return _sub_states()["EDIT_OVERLAP"]


async def start_edit_dest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        return ConversationHandler.END
    context.user_data["edit_sub_id"] = sub_id
    context.user_data["twitch_username"] = sub.twitch_username
    context.user_data["twitch_user_id"] = sub.twitch_user_id
    context.user_data["message_template"] = sub.message_template
    context.user_data["ignore_keywords"] = sub.ignore_keywords
    context.user_data["use_global_ignore"] = sub.use_global_ignore
    context.user_data["disable_link_preview"] = sub.disable_link_preview
    context.user_data["disable_notification"] = sub.disable_notification
    context.user_data["suppress_repeat_minutes"] = sub.suppress_repeat_minutes
    context.user_data["alert_type"] = _alert_type_from_sub(sub)
    context.user_data["notify_on_live"] = sub.notify_on_live
    context.user_data["notify_on_end"] = sub.notify_on_end
    context.user_data["notify_on_category_change"] = sub.notify_on_category_change
    context.user_data["delete_other_alerts"] = False
    context.user_data["wizard_edit"] = True
    from handlers.wizard import DEST_EDIT_SNAPSHOT

    # /cancel (or an abandoned picker) must return to this destination, not
    # leave the alert paused with an unset destination.
    context.user_data[DEST_EDIT_SNAPSHOT] = {
        "sub_id": sub_id,
        "dest_type": sub.dest_type,
        "chat_id": int(sub.chat_id or 0),
        "thread_id": sub.thread_id,
        "enabled": bool(sub.enabled),
    }
    await query.edit_message_text(
        t("dest_prompt", lang),
        reply_markup=dest_keyboard(
            lang,
            allow_vk=str(context.user_data.get("alert_type") or "") in ("", "live"),
            back_callback=f"edit_sec:{sub_id}:root",
        ),
    )
    _set_wizard_back(context, _sub_states()["DEST_TYPE"])
    return _sub_states()["DEST_TYPE"]


async def on_edit_bool_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    lang = _user_lang(context, query.from_user.id)
    parts = query.data.split(":")
    sub_id = int(parts[1])
    field = parts[2]
    if field == "defaults_locked":
        from handlers.stream_defaults import on_defaults_locked

        await on_defaults_locked(update, context)
        return
    if field == "apply_defaults":
        from handlers.stream_defaults import on_edit_apply_defaults

        await on_edit_apply_defaults(update, context)
        return
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if bool(getattr(sub, "use_stream_defaults", False)) and field not in (
        "dest",
        "change_type",
        "copy",
        "copy_change",
        "apply_defaults",
    ):
        await query.answer(t("stream_defaults_locked", lang), show_alert=True)
        return

    async def _reshow_edit_menu(current: Subscription) -> None:
        from bot import _current_edit_section

        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=current.twitch_username
        )
        section = _current_edit_section(context, field)
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=current.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                current, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    if field == "strip":
        await query.answer()
        enabled = not bool(sub.strip_name_mentions)
        db.update_subscription(sub_id, query.from_user.id, strip_name_mentions=enabled)
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    if field == "live_remind":
        if _alert_type_from_sub(sub) != "upcoming" or not beta_features.is_enabled(
            db, query.from_user.id, "live-remind-button"
        ):
            await query.answer()
            return
        await query.answer()
        enabled = not bool(sub.attach_live_remind_button)
        kwargs = {"attach_live_remind_button": enabled}
        if not enabled:
            from custom_buttons import parse_custom_buttons

            if not parse_custom_buttons(getattr(sub, "custom_buttons", None)):
                kwargs["button_style"] = ""
        db.update_subscription(sub_id, query.from_user.id, **kwargs)
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    if field == "sched_block_reps":
        if (
            _alert_type_from_sub(sub) != "upcoming"
            or int(sub.schedule_reminder_minutes or 0) <= 0
        ):
            await query.answer()
            return
        await query.answer()
        enabled = not bool(getattr(sub, "schedule_reminder_block_repeats", False))
        db.update_subscription(
            sub_id, query.from_user.id, schedule_reminder_block_repeats=enabled
        )
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    if field == "delete_old":
        if sub.dest_type == "dm":
            await query.answer()
            await _reshow_edit_menu(sub)
            return
        if not await prem.has_feature(
            context.bot, db, query.from_user.id, "delete_prev", channel=sub.twitch_username
        ):
            from premium_handlers import send_premium_screen

            await query.answer()
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_field",
                feature="delete_prev",
            )
            return
        await query.answer()
        enabled = not bool(sub.delete_previous)
        db.update_subscription(
            sub_id,
            query.from_user.id,
            delete_previous=enabled,
            notify_delete_fail=enabled,
            delete_other_alerts=False,
        )
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    if field == "end_edit":
        if not sub.notify_on_end:
            await query.answer()
            await _reshow_edit_menu(sub)
            return
        turning_on = not bool(getattr(sub, "end_edit_live_alert", False))
        if turning_on and not await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            "advanced_mode",
            channel=sub.twitch_username,
        ):
            from premium_handlers import send_premium_screen

            await query.answer()
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_field",
                feature="advanced_mode",
            )
            return
        await query.answer()
        db.update_subscription(
            sub_id, query.from_user.id, end_edit_live_alert=turning_on
        )
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    if field == "pin_message":
        if sub.dest_type == "dm":
            await query.answer()
            await _reshow_edit_menu(sub)
            return
        if not await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            "pin_message",
            channel=sub.twitch_username,
        ):
            from premium_handlers import send_premium_screen

            await query.answer()
            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_field",
                feature="pin_message",
            )
            return
        await query.answer()
        enabled = not bool(getattr(sub, "pin_message", False))
        if not enabled and getattr(sub, "pinned_message_id", None):
            from handlers.delivery import unpin_subscription_alert

            await unpin_subscription_alert(context.bot, db, sub)
        db.update_subscription(sub_id, query.from_user.id, pin_message=enabled)
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    if field == "preview":
        want_on = bool(sub.disable_link_preview)
        await query.answer()
        # Image hides the preview row; still refuse if present.
        if want_on and sub.image_file_id:
            sub = db.get_subscription(sub_id, query.from_user.id) or sub
            await _reshow_edit_menu(sub)
            return
        db.update_subscription(
            sub_id, query.from_user.id, disable_link_preview=not want_on
        )
        sub = db.get_subscription(sub_id, query.from_user.id) or sub
        await _reshow_edit_menu(sub)
        return
    await query.answer()
    await _reshow_edit_menu(sub)


async def on_edit_set(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = query.data.split(":")
    sub_id = int(parts[1])
    field = parts[2]
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, query.from_user.id)
    if not sub:
        await query.edit_message_text(t("sub_not_found", lang))
        return

    async def _reshow_edit_menu(current: Subscription) -> None:
        from bot import _current_edit_section

        show_adv = await prem.advanced_mode_on(
            context.bot, db, query.from_user.id, channel=current.twitch_username
        )
        section = _current_edit_section(context, field)
        await query.edit_message_text(
            _edit_menu_text(
                lang,
                sub_id=_owner_sub_number(db, query.from_user.id, sub_id),
                username=current.twitch_username,
                show_advanced=show_adv,
                section=section,
            ),
            reply_markup=_edit_options_for_sub(
                current, lang, show_advanced=show_adv, db=db, section=section
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    value = parts[3] == "1"
    if field == "delete_old" and sub.dest_type == "dm":
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if field == "delete_old":
        # Same gate as edit_f:delete_old — crafted edit_set must not bypass Premium.
        if not await prem.has_feature(
            context.bot,
            db,
            query.from_user.id,
            "delete_prev",
            channel=sub.twitch_username,
        ):
            from premium_handlers import send_premium_screen

            await query.edit_message_text(
                t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
            )
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="edit_field",
                feature="delete_prev",
            )
            return
    if field == "delete_old":
        kwargs: dict = {
            "delete_previous": value,
            "notify_delete_fail": value,
            "delete_other_alerts": False,
        }
    elif field == "preview":
        # value True = disable preview; False = show preview.
        # Image conflict: quietly keep preview off.
        if not value and sub.image_file_id:
            kwargs = {"disable_link_preview": True}
        else:
            kwargs = {"disable_link_preview": value}
    elif field == "repeat":
        kwargs = {"suppress_repeat_minutes": 0} if value else None
        if kwargs is None:
            return
    else:
        return
    if db.update_subscription(sub_id, query.from_user.id, **kwargs):
        sub_num = _owner_sub_number(db, query.from_user.id, sub_id)
        await query.edit_message_text(
            t("edit_updated", lang, sub_id=sub_num),
            reply_markup=edit_updated_keyboard(sub_id, lang),
        )
    else:
        await query.edit_message_text(t("sub_not_found", lang))


async def open_delete_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Multi-select delete (inline list button or legacy reply «Delete several»)."""
    context.user_data.clear()
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    chat_id = reply_chat_id(update)
    subs = _subs_for_owner(db, user_id)
    if not subs:
        await _pulse_reply_keyboard(
            context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
        )
        await context.bot.send_message(chat_id, t("no_subs_short", lang))
        return
    context.user_data["delete_selected"] = set()
    context.user_data["delete_page"] = 0
    types = _edit_present_types(subs)
    await _pulse_reply_keyboard(
        context.bot, chat_id, _menu(lang, user_id), user_id=user_id, lang=lang
    )
    if len(types) > 1:
        extra_rows: list[list[InlineKeyboardButton]] = []
        if _deleted_subscriptions_cart_enabled(db, user_id):
            extra_rows.append(
                [InlineKeyboardButton(t("btn_cart", lang), callback_data="delete_cart_open")]
            )
        markup = _alert_type_pick_keyboard(
            lang, types, "delete_type", extra_rows=extra_rows or None
        )
        await context.bot.send_message(
            chat_id, t("delete_type_pick", lang), reply_markup=markup
        )
        return
    await context.bot.send_message(
        chat_id,
        t("delete_pick", lang),
        reply_markup=_delete_pick_keyboard(db, user_id, lang, subs, set()),
    )


async def delete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Legacy reply «Delete several» → multi-select delete."""
    await open_delete_menu(update, context)


async def on_delete_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    kind = query.data.split(":", 1)[1]
    if kind not in _EDIT_ALERT_TYPE_ORDER:
        return
    db: Database = context.application.bot_data["db"]
    filtered = [
        s for s in _subs_for_owner(db, user_id) if _alert_type_from_sub(s) == kind
    ]
    if not filtered:
        await query.edit_message_text(t("no_subs_short", lang))
        return
    context.user_data["delete_selected"] = set()
    context.user_data["delete_type"] = kind
    context.user_data["delete_page"] = 0
    await query.edit_message_text(
        t("delete_pick", lang),
        reply_markup=_delete_pick_keyboard(db, user_id, lang, filtered, set()),
    )


def _delete_subs_for_owner(
    db: Database, owner_id: int, context: ContextTypes.DEFAULT_TYPE
) -> list[Subscription]:
    subs = _subs_for_owner(db, owner_id)
    kind = context.user_data.get("delete_type")
    if kind in _EDIT_ALERT_TYPE_ORDER:
        return [s for s in subs if _alert_type_from_sub(s) == kind]
    return subs


def _delete_pick_keyboard(
    db: Database,
    owner_id: int,
    lang: str,
    subs: list[Subscription],
    selected: set[int],
    *,
    page: int = 0,
) -> InlineKeyboardMarkup:
    total = max(1, (len(subs) + _PICK_PAGE_SIZE - 1) // _PICK_PAGE_SIZE) if subs else 1
    page = max(0, min(page, total - 1))
    start = page * _PICK_PAGE_SIZE
    page_subs = subs[start : start + _PICK_PAGE_SIZE]
    numbers = _owner_sub_numbers(db, owner_id)
    rows: list[list[InlineKeyboardButton]] = []
    for s in page_subs:
        mark = "✅ " if s.id in selected else ""
        num = numbers.get(s.id, s.id)
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark}🗑 #{num} {s.twitch_username}",
                    callback_data=f"delete_sel:{s.id}",
                )
            ]
        )
    if total > 1:
        rows.append(_subs_page_nav_row("delete_page", page, total))
    rows.append(
        [InlineKeyboardButton(t("delete_all", lang), callback_data="delete_all")]
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("delete_go", lang, count=len(selected)),
                callback_data="delete_go",
            )
        ]
    )
    if selected:
        rows.append(
            [InlineKeyboardButton(t("delete_clear", lang), callback_data="delete_clear")]
        )
    if _deleted_subscriptions_cart_enabled(db, owner_id):
        rows.append(
            [InlineKeyboardButton(t("btn_cart", lang), callback_data="delete_cart_open")]
        )
    return InlineKeyboardMarkup(rows)


async def on_delete_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":noop"):
        return
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    try:
        page = int(query.data.rsplit(":", 1)[1])
    except (TypeError, ValueError, IndexError):
        return
    db: Database = context.application.bot_data["db"]
    selected: set[int] = set(context.user_data.get("delete_selected") or ())
    subs = _delete_subs_for_owner(db, user_id, context)
    context.user_data["delete_page"] = page
    try:
        await query.edit_message_reply_markup(
            reply_markup=_delete_pick_keyboard(
                db, user_id, lang, subs, selected, page=page
            )
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def on_delete_page_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


async def on_delete_sel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    sub_id = int(query.data.split(":", 1)[1])
    selected: set[int] = context.user_data.setdefault("delete_selected", set())
    if sub_id in selected:
        selected.discard(sub_id)
    else:
        selected.add(sub_id)
    db: Database = context.application.bot_data["db"]
    subs = _delete_subs_for_owner(db, user_id, context)
    page = int(context.user_data.get("delete_page") or 0)
    await query.edit_message_reply_markup(
        reply_markup=_delete_pick_keyboard(
            db, user_id, lang, subs, selected, page=page
        )
    )


async def on_delete_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    context.user_data["delete_selected"] = set()
    db: Database = context.application.bot_data["db"]
    subs = _delete_subs_for_owner(db, user_id, context)
    page = int(context.user_data.get("delete_page") or 0)
    await query.edit_message_reply_markup(
        reply_markup=_delete_pick_keyboard(db, user_id, lang, subs, set(), page=page)
    )


def _cart_present_types(items: list) -> list[str]:
    present = {getattr(item, "alert_type", None) or "live" for item in items}
    return [kind for kind in _EDIT_ALERT_TYPE_ORDER if kind in present]


def _cart_items_of_type(items: list, kind: str | None) -> list:
    if kind not in _EDIT_ALERT_TYPE_ORDER:
        return list(items)
    return [
        item
        for item in items
        if (getattr(item, "alert_type", None) or "live") == kind
    ]


def _delete_cart_view(items: list, kind: str | None) -> tuple[list[str], str | None, list]:
    types = _cart_present_types(items)
    if kind not in types:
        kind = None
    if kind is None and len(types) == 1:
        kind = types[0]
    view = _cart_items_of_type(items, kind) if kind else list(items)
    return types, kind, view


def _cart_item_display_name(item) -> str:
    return str(getattr(item, "twitch_username", "") or "") or str(
        getattr(item, "twitch_user_id", "") or ""
    )


def _delete_cart_keyboard(
    lang: str,
    numbered_items: list[tuple[int, object]],
    selected: set[int],
    *,
    page: int = 0,
    total_pages: int = 1,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, item in numbered_items:
        cart_id = int(item.cart_id)
        display = _cart_item_display_name(item)
        mark = "✅ " if cart_id in selected else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark}♻️ #{idx} {display}".strip(),
                    callback_data=f"delete_cart_sel:{cart_id}",
                )
            ]
        )
    if total_pages > 1:
        rows.append(_subs_page_nav_row("delete_cart_page", page, total_pages))
    if selected:
        rows.append(
            [
                InlineKeyboardButton(
                    t("cart_clear", lang),
                    callback_data="delete_cart_clear",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("cart_restore_go", lang, count=len(selected)),
                callback_data="delete_cart_restore_go",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _format_cart_overview_lines(
    bot,
    lang: str,
    items: list,
    *,
    owner_id: int = 0,
) -> list[tuple[str, object]]:
    """Same detail cards as «Мои подписки», keyed by cart index."""
    from discord_webhook import mask_webhook_url
    from token_crypto import try_decrypt_secret

    chat_names: dict[int, str] = {}
    unique_tg: dict[int, Subscription] = {}
    numbered: list[tuple[int, object, Subscription]] = []
    for idx, item in enumerate(items, 1):
        snap = getattr(item, "snapshot", None) or {}
        sub = subscription_from_cart_snapshot(
            snap, sub_id=idx, owner_id=owner_id
        )
        numbered.append((idx, item, sub))
        if sub.dest_type in ("discord", "webhook", "max", "vk"):
            continue
        if sub.chat_id and sub.chat_id not in unique_tg:
            unique_tg[sub.chat_id] = sub
    if unique_tg:
        sem = asyncio.Semaphore(_CHAT_NAME_FETCH_CONCURRENCY)

        async def _prefetch(sample: Subscription) -> None:
            async with sem:
                await _resolve_chat_display_name(bot, sample, cache=chat_names)

        await asyncio.gather(*(_prefetch(s) for s in unique_tg.values()))

    blocks: list[tuple[str, object]] = []
    for idx, item, sub in numbered:
        try:
            if sub.dest_type == "discord":
                plain = try_decrypt_secret(str(sub.discord_webhook or ""))
                chat_display = (
                    mask_webhook_url(plain or "")
                    if plain
                    else dest_label("discord", lang)
                )
            elif sub.dest_type == "webhook":
                import outbound_webhook as owh

                plain = try_decrypt_secret(str(sub.webhook_url or ""))
                chat_display = (
                    owh.mask_webhook_url(plain or "")
                    if plain
                    else dest_label("webhook", lang)
                )
            elif sub.dest_type == "max":
                chat_display = dest_label("max", lang)
            elif sub.dest_type == "vk":
                chat_display = (
                    f"{dest_label('vk', lang)} (vk.com/club{sub.chat_id})"
                    if sub.chat_id
                    else dest_label("vk", lang)
                )
            else:
                chat_display = await _resolve_chat_display_name(
                    bot, sub, cache=chat_names
                )
            line = _format_sub_line(
                sub, lang, idx, chat_display=chat_display
            )
        except Exception:
            logger.exception(
                "Failed to format cart item %s for list", getattr(item, "cart_id", "?")
            )
            uname = html.escape(_cart_item_display_name(item))
            line = f"♻️ #{idx} — {uname}"
        blocks.append((line, item))
    return blocks


def _build_cart_list_pages(
    title: str,
    numbered_blocks: list[tuple[str, int, object]],
) -> list[tuple[str, list[tuple[int, object]]]]:
    """Paginate cart detail text the same way as the subscriptions list."""
    pages: list[tuple[str, list[tuple[int, object]]]] = []
    buf = title
    page_items: list[tuple[int, object]] = []
    for block, idx, item in numbered_blocks:
        candidate = f"{buf}\n{block}" if buf else block
        if buf and page_items and len(candidate) > _SUBS_LIST_PAGE_LIMIT:
            pages.append((buf, page_items))
            buf = f"{title}{block}" if title else block
            page_items = [(idx, item)]
            if len(buf) > _SUBS_LIST_PAGE_LIMIT:
                buf = buf[: _SUBS_LIST_PAGE_LIMIT - 1].rstrip() + "…"
        else:
            buf = (
                candidate
                if len(candidate) <= _SUBS_LIST_PAGE_LIMIT
                else candidate[: _SUBS_LIST_PAGE_LIMIT - 1].rstrip() + "…"
            )
            page_items.append((idx, item))
    if buf or page_items:
        pages.append((buf, page_items))
    return pages or [(title.strip() or "—", [])]


async def _compose_delete_cart_message(
    bot,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    view: list,
    selected: set[int],
    *,
    days: int,
    page: int = 0,
    owner_id: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    owner_id = int(
        owner_id or context.user_data.get("delete_cart_owner_id") or 0
    )
    title = t("cart_prompt", lang, days=days) + "\n\n"
    line_blocks = await _format_cart_overview_lines(
        bot, lang, view, owner_id=owner_id
    )
    numbered_blocks = [
        (line, pos, item) for pos, (line, item) in enumerate(line_blocks, 1)
    ]
    pages = _build_cart_list_pages(title, numbered_blocks)
    page = max(0, min(int(page), len(pages) - 1))
    text, page_items = pages[page]
    context.user_data["delete_cart_pages"] = pages
    context.user_data["delete_cart_page"] = page
    markup = _delete_cart_keyboard(
        lang,
        page_items,
        selected,
        page=page,
        total_pages=len(pages),
    )
    return text, markup


def _store_delete_cart_state(
    context: ContextTypes.DEFAULT_TYPE,
    items: list,
    *,
    days: int,
    kind: str | None,
    selected: set[int] | None = None,
    owner_id: int | None = None,
) -> tuple[list[str], str | None, list]:
    types, kind, view = _delete_cart_view(items, kind)
    context.user_data["delete_cart_days"] = days
    context.user_data["delete_cart_all_items"] = items
    context.user_data["delete_cart_items"] = view
    context.user_data["delete_cart_type"] = kind
    context.user_data["delete_cart_order"] = [int(i.cart_id) for i in view]
    context.user_data["delete_cart_selected"] = set(selected or ())
    if owner_id is not None:
        context.user_data["delete_cart_owner_id"] = int(owner_id)
    return types, kind, view


async def on_delete_cart_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        return
    is_demo = demo_mode.is_active(user_id)
    days = prem.deleted_subscriptions_cart_days(db, user_id)
    items = db.list_deleted_subscriptions(
        user_id, days=days, is_demo=is_demo, limit=100
    )
    await _show_delete_cart(
        query, context, lang, items, days=days, kind=None, selected=set()
    )


async def _show_delete_cart(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    items: list,
    *,
    days: int,
    kind: str | None,
    selected: set[int],
    prefix: str = "",
    page: int = 0,
) -> None:
    owner_id = int(query.from_user.id) if query and query.from_user else 0
    types, kind, view = _store_delete_cart_state(
        context,
        items,
        days=days,
        kind=kind,
        selected=selected,
        owner_id=owner_id,
    )
    parse_mode = None
    disable_preview = False
    if not items:
        text = t("cart_empty", lang, days=days)
        markup = None
    elif kind is None and len(types) > 1:
        text = t("cart_type_pick", lang)
        markup = _alert_type_pick_keyboard(lang, types, "delete_cart_type")
    else:
        if not view:
            text = t("cart_empty", lang, days=days)
            markup = None
        else:
            text, markup = await _compose_delete_cart_message(
                context.bot,
                context,
                lang,
                view,
                selected,
                days=days,
                page=page,
                owner_id=owner_id,
            )
            parse_mode = ParseMode.HTML
            disable_preview = True
    if prefix:
        text = prefix + text
    await query.edit_message_text(
        text,
        reply_markup=markup,
        parse_mode=parse_mode,
        disable_web_page_preview=disable_preview,
    )


def _current_cart_page_keyboard(
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    selected: set[int],
) -> InlineKeyboardMarkup:
    pages = context.user_data.get("delete_cart_pages") or []
    page = int(context.user_data.get("delete_cart_page") or 0)
    if pages:
        page = max(0, min(page, len(pages) - 1))
        page_items = pages[page][1]
        return _delete_cart_keyboard(
            lang,
            page_items,
            selected,
            page=page,
            total_pages=len(pages),
        )
    items = context.user_data.get("delete_cart_items") or []
    numbered = list(enumerate(items, 1))
    return _delete_cart_keyboard(lang, numbered, selected)


async def on_delete_cart_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        return
    kind = (query.data or "").split(":", 1)[-1]
    if kind not in _EDIT_ALERT_TYPE_ORDER:
        return
    days = int(context.user_data.get("delete_cart_days") or 10)
    items = context.user_data.get("delete_cart_all_items")
    if not items:
        is_demo = demo_mode.is_active(user_id)
        items = db.list_deleted_subscriptions(user_id, days=days, is_demo=is_demo, limit=100)
    await _show_delete_cart(
        query, context, lang, items, days=days, kind=kind, selected=set()
    )


async def on_delete_cart_sel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        return
    cart_id = int((query.data or "").split(":", 1)[-1])

    selected: set[int] = context.user_data.setdefault("delete_cart_selected", set())
    if cart_id in selected:
        selected.discard(cart_id)
    else:
        selected.add(cart_id)

    items = context.user_data.get("delete_cart_items") or []
    days = int(context.user_data.get("delete_cart_days") or 10)
    if not items:
        is_demo = demo_mode.is_active(user_id)
        all_items = db.list_deleted_subscriptions(
            user_id, days=days, is_demo=is_demo, limit=100
        )
        kind = context.user_data.get("delete_cart_type")
        _, kind, items = _store_delete_cart_state(
            context,
            all_items,
            days=days,
            kind=kind,
            selected=selected,
            owner_id=user_id,
        )
        if items and not context.user_data.get("delete_cart_pages"):
            await _compose_delete_cart_message(
                context.bot,
                context,
                lang,
                items,
                selected,
                days=days,
                owner_id=user_id,
            )

    await query.edit_message_reply_markup(
        reply_markup=_current_cart_page_keyboard(context, lang, selected)
    )


async def on_delete_cart_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        return
    context.user_data["delete_cart_selected"] = set()
    await query.edit_message_reply_markup(
        reply_markup=_current_cart_page_keyboard(context, lang, set())
    )


async def on_delete_cart_page(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        return
    raw = (query.data or "").split(":", 1)[-1]
    if raw == "noop":
        return
    try:
        page = int(raw)
    except ValueError:
        return
    pages = context.user_data.get("delete_cart_pages") or []
    view = context.user_data.get("delete_cart_items") or []
    days = int(context.user_data.get("delete_cart_days") or 10)
    selected: set[int] = set(context.user_data.get("delete_cart_selected") or ())
    if not pages and view:
        text, markup = await _compose_delete_cart_message(
            context.bot,
            context,
            lang,
            view,
            selected,
            days=days,
            page=page,
            owner_id=user_id,
        )
    elif pages:
        page = max(0, min(page, len(pages) - 1))
        text, page_items = pages[page]
        context.user_data["delete_cart_page"] = page
        markup = _delete_cart_keyboard(
            lang,
            page_items,
            selected,
            page=page,
            total_pages=len(pages),
        )
    else:
        return
    try:
        await query.edit_message_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if not _is_unchanged_message_edit(exc):
            raise


async def on_delete_cart_page_noop(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query:
        await query.answer()


async def on_delete_cart_restore_go(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _deleted_subscriptions_cart_enabled(db, user_id):
        await query.answer()
        return
    selected: set[int] = set(context.user_data.get("delete_cart_selected") or ())
    if not selected:
        await query.answer(t("cart_restore_none", lang), show_alert=True)
        return

    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    days = int(context.user_data.get("delete_cart_days") or prem.deleted_subscriptions_cart_days(db, user_id))
    is_demo = demo_mode.is_active(user_id)
    kind = context.user_data.get("delete_cart_type")

    remaining = max(0, int(MAX_SUBSCRIPTIONS_PER_OWNER) - len(_subs_for_owner(db, user_id)))
    if remaining <= 0:
        await query.answer(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER),
            show_alert=True,
        )
        return

    order: list[int] = context.user_data.get("delete_cart_order") or []
    selected_in_order = [cid for cid in order if cid in selected]
    restore_ids = selected_in_order[:remaining]
    active_slots = prem.active_subscription_slots(db, user_id, demo=is_demo)
    max_enabled = None if active_slots.unlimited else active_slots.remaining
    restored, enabled_restored = db.restore_deleted_subscriptions(
        user_id,
        restore_ids,
        days=days,
        is_demo=is_demo,
        max_enabled=max_enabled,
    )
    limit_skipped = max(0, len(selected_in_order) - remaining)
    paused_due_active = max(0, restored - enabled_restored)

    items = db.list_deleted_subscriptions(user_id, days=days, is_demo=is_demo, limit=100)
    if limit_skipped > 0:
        restored_text = t(
            "cart_restored_partial",
            lang,
            restored=restored,
            skipped=limit_skipped,
            limit=MAX_SUBSCRIPTIONS_PER_OWNER,
        )
    else:
        restored_text = t("cart_restored", lang, count=restored)
    if paused_due_active > 0:
        restored_text += t(
            "cart_restored_active_paused",
            lang,
            paused=paused_due_active,
            limit=prem.free_active_limit(),
        )
    await query.answer()
    await _show_delete_cart(
        query,
        context,
        lang,
        items,
        days=days,
        kind=kind,
        selected=set(),
        prefix=restored_text + "\n\n",
    )


async def on_welcome_demo_enable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except BadRequest:
        return
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    sub_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if sub.enabled:
        await query.edit_message_text(
            t("welcome_demo_enabled", lang, channel=sub.twitch_username),
            reply_markup=welcome_demo_keyboard(lang, sub_id, enabled=True),
        )
        return
    if not await prem.alert_type_entitled(context.bot, db, user_id, sub):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t(
                "premium_enable_need_feature",
                lang,
                feature=t(prem.feature_label_key("alert_types"), lang),
            )
        )
        await send_premium_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="welcome_demo_enable",
            feature="alert_types",
        )
        return
    if not await prem.may_enable_subscription_async(
        context.bot, db, user_id, twitch_username=sub.twitch_username
    ):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t("premium_active_limit", lang, limit=prem.free_active_limit())
        )
        await send_premium_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="welcome_demo_enable",
            feature="active_limit",
        )
        return
    new_state = db.toggle_subscription(sub_id, user_id)
    if new_state is None:
        await query.edit_message_text(t("sub_not_found", lang))
        return
    analytics.capture(
        user_id,
        "welcome_demo_subscription_enabled",
        {"sub_id": sub_id, "channel": sub.twitch_username},
    )
    await query.edit_message_text(
        t("welcome_demo_enabled", lang, channel=sub.twitch_username),
        reply_markup=welcome_demo_keyboard(lang, sub_id, enabled=True),
    )


async def on_welcome_demo_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    sub_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    to_cart = _deleted_subscriptions_cart_enabled(db, user_id)
    if not db.delete_subscription(sub_id, user_id, to_cart=to_cart):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    analytics.capture(user_id, "welcome_demo_subscription_deleted", {"sub_id": sub_id})
    await query.edit_message_text(t("welcome_demo_deleted", lang))


async def offer_due_welcome_demos(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send deferred opt-in demo offer to users with zero subscriptions after 24h."""
    from bot import _pick_welcome_demo_channel
    from outbound_messages import note_outbound
    from telegram.error import BadRequest, Forbidden

    db: Database = context.application.bot_data["db"]
    bot = context.bot
    due_ids = db.list_due_welcome_demo_offers()
    for user_id in due_ids:
        # Clear first so a crash mid-loop does not re-spam forever.
        db.clear_welcome_demo_due_at(user_id)
        if db.get_subscriptions_by_owner(user_id):
            continue
        if db.is_bot_blocked(user_id):
            continue
        lang = db.get_user_locale(user_id) or "ru"
        channel = await _pick_welcome_demo_channel(context.application, user_id, lang)
        if not channel:
            analytics.capture(user_id, "welcome_demo_offer_skipped", {"reason": "no_channel"})
            continue
        # Same-day exclusivity with trial / pay-abandon / unfinished-wizard nudges.
        if not db.try_claim_engagement_nudge_day(user_id):
            analytics.capture(
                user_id, "welcome_demo_offer_skipped", {"reason": "engagement_nudge_day"}
            )
            continue
        try:
            await bot.send_message(
                user_id,
                t("start_welcome_demo_offer", lang, channel=channel),
                reply_markup=welcome_demo_offer_keyboard(lang),
            )
        except (BadRequest, Forbidden) as exc:
            from handlers.delivery import _is_user_blocked_error, apply_user_blocked

            if _is_user_blocked_error(exc):
                apply_user_blocked(db, user_id, source="welcome_demo_offer")
            logger.warning("welcome demo offer failed user=%s: %s", user_id, exc)
            continue
        note_outbound(user_id, "welcome_demo_offer")
        analytics.capture(
            user_id, "welcome_demo_offer_sent", {"channel": channel}
        )


async def offer_due_wizard_draft_reminds(context: ContextTypes.DEFAULT_TYPE) -> None:
    """One-shot DM: unfinished create-wizard draft still present ~24h after first open."""
    from handlers.wizard import _unfinished_drafts
    from i18n import wizard_draft_remind_keyboard
    from outbound_messages import note_outbound
    from telegram.error import BadRequest, Forbidden

    db: Database = context.application.bot_data["db"]
    bot = context.bot
    due_ids = db.claim_due_wizard_draft_reminds()
    for user_id in due_ids:
        drafts = _unfinished_drafts(db, user_id)
        if not drafts:
            analytics.capture(
                user_id, "wizard_draft_remind_skipped", {"reason": "no_draft"}
            )
            continue
        if db.is_bot_blocked(user_id):
            continue
        if not db.try_claim_engagement_nudge_day(user_id):
            analytics.capture(
                user_id,
                "wizard_draft_remind_skipped",
                {"reason": "engagement_nudge_day"},
            )
            continue
        lang = db.get_user_locale(user_id) or "ru"
        draft = max(drafts, key=lambda s: int(s.id))
        try:
            await bot.send_message(
                user_id,
                t("wizard_draft_remind", lang),
                reply_markup=wizard_draft_remind_keyboard(lang),
            )
        except (BadRequest, Forbidden) as exc:
            from handlers.delivery import _is_user_blocked_error, apply_user_blocked

            if _is_user_blocked_error(exc):
                apply_user_blocked(db, user_id, source="wizard_draft_remind")
            logger.warning("wizard draft remind failed user=%s: %s", user_id, exc)
            continue
        note_outbound(user_id, "wizard_draft_remind")
        analytics.capture(
            user_id,
            "wizard_draft_remind_sent",
            {"sub_id": int(draft.id)},
        )


async def on_welcome_demo_offer_yes(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except BadRequest:
        return
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.clear_welcome_demo_due_at(user_id)
    from bot import _ensure_welcome_premium_channel_subscription

    seeded = await _ensure_welcome_premium_channel_subscription(
        context.application, context.bot, user_id, lang, enabled=True
    )
    if not seeded:
        await query.edit_message_text(t("welcome_demo_offer_unavailable", lang))
        analytics.capture(user_id, "welcome_demo_offer_accepted", {"ok": False})
        return
    sub_id, channel, _enabled = seeded
    analytics.capture(
        user_id,
        "welcome_demo_offer_accepted",
        {"ok": True, "sub_id": sub_id, "channel": channel},
    )
    analytics.capture(
        user_id,
        "welcome_demo_subscription_enabled",
        {"sub_id": sub_id, "channel": channel, "source": "offer"},
    )
    await query.edit_message_text(
        t("welcome_demo_enabled", lang, channel=channel),
        reply_markup=welcome_demo_keyboard(lang, sub_id, enabled=True),
    )


async def on_welcome_demo_offer_no(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    db.clear_welcome_demo_due_at(user_id)
    analytics.capture(user_id, "welcome_demo_offer_declined")
    await query.edit_message_text(t("welcome_demo_offer_declined", lang))


async def on_welcome_demo_offer_new(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Start «Новая подписка» from the deferred demo offer."""
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    db: Database = context.application.bot_data["db"]
    db.clear_welcome_demo_due_at(user_id)
    analytics.capture(user_id, "welcome_demo_offer_new_sub")
    await retire_setup_card(context.bot, query, context)
    from handlers.wizard import start_new_subscription

    return await start_new_subscription(update, context)


async def on_wizard_draft_remind_go(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Open create wizard from unfinished-draft remind DM (shows draft resume)."""
    query = update.callback_query
    await query.answer()
    analytics.capture(query.from_user.id, "wizard_draft_remind_go")
    await retire_setup_card(context.bot, query, context)
    from handlers.wizard import start_new_subscription

    return await start_new_subscription(update, context)


async def on_delivery_fail_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    to_cart = _deleted_subscriptions_cart_enabled(db, user_id)
    if not db.delete_subscription(sub_id, user_id, to_cart=to_cart):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    sub_num = _owner_sub_number(db, user_id, sub_id)
    await query.edit_message_text(t("sub_deleted", lang, sub_id=sub_num))


async def on_delete_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    subs = _delete_subs_for_owner(db, user_id, context)
    if not subs:
        await query.answer(t("no_subs_short", lang), show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(
        t("delete_all_confirm", lang),
        reply_markup=delete_all_confirm_keyboard(lang),
    )


async def on_delete_all_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    choice = query.data.rsplit(":", 1)[-1]
    db: Database = context.application.bot_data["db"]
    if choice == "no":
        await query.answer()
        subs = _delete_subs_for_owner(db, user_id, context)
        selected: set[int] = set(context.user_data.get("delete_selected") or ())
        page = int(context.user_data.get("delete_page") or 0)
        await query.edit_message_text(
            t("delete_pick", lang),
            reply_markup=_delete_pick_keyboard(
                db, user_id, lang, subs, selected, page=page
            ),
        )
        return
    if choice != "yes":
        return
    await query.answer()
    subs = _delete_subs_for_owner(db, user_id, context)
    deleted = 0
    to_cart = _deleted_subscriptions_cart_enabled(db, user_id)
    for sub in subs:
        if not _sub_in_current_mode(sub, user_id):
            continue
        if db.delete_subscription(sub.id, user_id, to_cart=to_cart):
            deleted += 1
    context.user_data["delete_selected"] = set()
    context.user_data.pop("delete_type", None)
    await query.edit_message_text(t("subs_deleted", lang, count=deleted))


async def on_delete_go(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    selected: set[int] = set(context.user_data.get("delete_selected") or ())
    if not selected:
        await query.answer(t("delete_none", lang), show_alert=True)
        return
    await query.answer()
    db: Database = context.application.bot_data["db"]
    deleted = 0
    to_cart = _deleted_subscriptions_cart_enabled(db, user_id)
    for sub_id in list(selected):
        sub = db.get_subscription(sub_id, user_id)
        if sub is None or not _sub_in_current_mode(sub, user_id):
            continue
        if db.delete_subscription(sub_id, user_id, to_cart=to_cart):
            deleted += 1
    context.user_data["delete_selected"] = set()
    context.user_data.pop("delete_type", None)
    await query.edit_message_text(t("subs_deleted", lang, count=deleted))


async def on_list_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    try:
        sub_id = int(query.data.split(":", 1)[1])
    except (TypeError, ValueError, IndexError):
        return
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    sub_num = _owner_sub_number(db, user_id, sub_id)
    await query.edit_message_text(
        t(
            "list_delete_confirm",
            lang,
            sub_id=sub_num,
            username=sub.twitch_username,
        ),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("delete_all_yes", lang),
                        callback_data=f"list_del_ok:{sub_id}",
                    ),
                    InlineKeyboardButton(
                        t("delete_all_no", lang),
                        callback_data=f"list_del_no:{sub_id}",
                    ),
                ]
            ]
        ),
    )


async def on_list_delete_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    parts = (query.data or "").split(":")
    if len(parts) != 2:
        return
    action, raw_id = parts[0], parts[1]
    try:
        sub_id = int(raw_id)
    except (TypeError, ValueError):
        return
    db: Database = context.application.bot_data["db"]
    if action == "list_del_no":
        subs = _subs_for_owner(db, user_id)
        await _deliver_subs_list(
            bot=context.bot,
            db=db,
            owner_id=user_id,
            lang=lang,
            subs=subs,
            reply_message=query.message,
            query=query,
            context=context,
        )
        return
    if action != "list_del_ok":
        return
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    to_cart = _deleted_subscriptions_cart_enabled(db, user_id)
    if db.delete_subscription(sub_id, user_id, to_cart=to_cart):
        await query.edit_message_text(t("subs_deleted", lang, count=1))
    else:
        await query.edit_message_text(t("sub_not_found", lang))


async def _refresh_current_subs_list(
    *,
    bot,
    query,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    owner_id: int,
    lang: str,
) -> None:
    """Rebuild list text+keyboard for the current page; keep the list screen open."""
    pages = context.user_data.get("list_pages")
    page = int(context.user_data.get("list_page") or 0)
    if isinstance(pages, list) and pages:
        ids: list[int] = []
        seen: set[int] = set()
        for _, page_subs in pages:
            for s in page_subs:
                sid = int(s.id)
                if sid not in seen:
                    seen.add(sid)
                    ids.append(sid)
        by_id = {s.id: s for s in _subs_for_owner(db, owner_id)}
        subs = [by_id[sid] for sid in ids if sid in by_id]
    else:
        subs = _subs_for_owner(db, owner_id)
    if not subs:
        await query.edit_message_text(t("no_subs_short", lang))
        context.user_data.pop("list_pages", None)
        context.user_data.pop("list_page", None)
        return
    bot_username = await _bot_username(bot, context.application.bot_data)
    lines, ordered = await _format_subs_overview_lines(
        bot, db, owner_id, lang, subs=subs, bot_username=bot_username
    )
    new_pages = _build_subs_list_pages(
        t("subs_list", lang), list(zip(lines, ordered))
    )
    context.user_data["list_pages"] = new_pages
    page = max(0, min(page, len(new_pages) - 1))
    context.user_data["list_page"] = page
    text, page_subs = new_pages[page]
    list_kind = context.user_data.get("list_filter_kind")
    markup = _subs_list_keyboard(
        db,
        owner_id,
        lang,
        page_subs,
        page,
        len(new_pages),
        list_kind=list_kind if isinstance(list_kind, str) else None,
    )
    try:
        await query.edit_message_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
        await query.edit_message_reply_markup(reply_markup=markup)


async def on_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    # Answer before any free-chat / premium awaits — Telegram expires callback ids ~30s.
    try:
        await query.answer()
    except BadRequest:
        return
    lang = _user_lang(context, query.from_user.id)
    sub_id = int(query.data.split(":", 1)[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription_by_id(sub_id)
    if (
        sub is None
        or sub.owner_id != query.from_user.id
        or not _sub_in_current_mode(sub, query.from_user.id)
    ):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if not sub.enabled and getattr(sub, "trial_paused", False):
        if not await prem.has_premium(context.bot, db, query.from_user.id):
            from premium_handlers import send_premium_screen

            await query.edit_message_text(t("premium_trial_paused_enable", lang))
            await send_premium_screen(
                context.bot,
                query.from_user.id,
                lang,
                db,
                update=update,
                context=context,
                source="toggle_sub",
                feature="trial_paused",
            )
            return
    if not sub.enabled and not await prem.alert_type_entitled(
        context.bot, db, query.from_user.id, sub
    ):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t(
                "premium_enable_need_feature",
                lang,
                feature=t(prem.feature_label_key("alert_types"), lang),
            )
        )
        await send_premium_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="toggle_sub",
            feature="alert_types",
        )
        return
    if not sub.enabled and not await prem.can_enable_more_async(
        context.bot, db, query.from_user.id, twitch_username=sub.twitch_username
    ):
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t("premium_active_limit", lang, limit=prem.free_active_limit())
        )
        await send_premium_screen(
            context.bot,
            query.from_user.id,
            lang,
            db,
            update=update,
            context=context,
            source="toggle_sub",
            feature="active_limit",
        )
        return
    if not sub.enabled and not sub.destination_ready():
        await query.edit_message_text(t("draft_need_destination", lang))
        return
    was_enabled = bool(sub.enabled)
    new_state = db.toggle_subscription(sub_id, query.from_user.id)
    if new_state is None:
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if new_state and getattr(sub, "wizard_draft", False):
        # Manual enable from the list finishes the create-wizard draft.
        db.update_subscription(sub_id, query.from_user.id, wizard_draft=False)
    if was_enabled and not new_state and getattr(sub, "pinned_message_id", None):
        from handlers.delivery import unpin_subscription_alert

        await unpin_subscription_alert(context.bot, db, sub)
    await _refresh_current_subs_list(
        bot=context.bot,
        query=query,
        context=context,
        db=db,
        owner_id=query.from_user.id,
        lang=lang,
    )


def _alert_type_label(kind: str, lang: str) -> str:
    return t(f"alert_type_{kind}", lang)


def _other_alert_types(current: str) -> list[str]:
    # Drops / game / release / giveaway-watch need a game id — change/copy type cannot create them.
    return [
        kind
        for kind in _EDIT_ALERT_TYPE_ORDER
        if kind != current
        and kind not in ("drops", "game", "release", "giveaway_watch")
    ]


def _edit_alert_type_pick_keyboard(
    sub_id: int,
    lang: str,
    *,
    mode: str,
    current_type: str,
) -> InlineKeyboardMarkup:
    types = _other_alert_types(current_type)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                _alert_type_label(kind, lang),
                callback_data=f"edit_type_pick:{mode}:{sub_id}:{kind}",
            )
        ]
        for kind in types
    ]
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang),
                callback_data=f"edit_type_pick_cancel:{mode}:{sub_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


_TYPE_MIGRATION_KEYS = (
    "delete_previous",
    "notify_delete_fail",
    "disable_link_preview",
    "strip_name_mentions",
    "attach_chat_button",
    "attach_live_remind_button",
    "top_donations",
    "top_donations_template",
    "delay_minutes",
    "suppress_repeat_minutes",
    "repeat_notify_minutes",
    "block_overlap",
    "block_repeat_when_last",
    "schedule_reminder_minutes",
    "schedule_reminder_block_repeats",
    "schedule_reminder_configured",
    "notify_on_live",
    "notify_on_end",
    "notify_on_category_change",
    "notify_on_drops",
    "drops_game_id",
    "delete_other_alerts",
    "pin_message",
    "notify_on_schedule_cancel",
    "schedule_cancel_template",
    "notify_on_collab",
    "collab_message_template",
    "collab_edit_previous",
)


def _type_migration_kwargs(fields: dict) -> dict:
    return {key: fields[key] for key in _TYPE_MIGRATION_KEYS if key in fields}


async def _alert_type_allowed(
    bot,
    db: Database,
    owner_id: int,
    sub: Subscription,
    new_type: str,
    *,
    twitch: TwitchClient,
) -> str | None:
    if new_type == "live":
        return None
    if new_type == "drops" or _alert_type_from_sub(sub) == "drops":
        return "drops_type"
    if new_type == "game" or _alert_type_from_sub(sub) == "game":
        return "game_type"
    if new_type == "release" or _alert_type_from_sub(sub) == "release":
        return "release_type"
    if new_type == "giveaway_watch" or _alert_type_from_sub(sub) == "giveaway_watch":
        return "giveaway_watch_type"
    feature = "alert_types"
    if not await prem.has_feature(
        bot, db, owner_id, feature, channel=sub.twitch_username
    ):
        return "premium"
    if new_type == "upcoming":
        try:
            has_schedule = await asyncio.to_thread(
                twitch.has_channel_schedule, sub.twitch_user_id
            )
        except Exception:
            logger.exception("Twitch schedule check failed for %s", sub.twitch_user_id)
            has_schedule = False
        if not has_schedule:
            return "no_schedule"
    return None


def _add_subscription_from_snapshot(
    db: Database,
    owner_id: int,
    snapshot: dict,
    *,
    enabled: bool,
) -> int:
    return db.add_subscription(
        owner_id=owner_id,
        twitch_username=str(snapshot.get("twitch_username") or ""),
        twitch_user_id=str(snapshot.get("twitch_user_id") or ""),
        message_template=str(snapshot.get("message_template") or ""),
        dest_type=str(snapshot.get("dest_type") or "dm"),
        chat_id=int(snapshot.get("chat_id") or owner_id),
        thread_id=snapshot.get("thread_id"),
        delete_previous=bool(snapshot.get("delete_previous")),
        notify_delete_fail=bool(snapshot.get("delete_previous")),
        disable_link_preview=bool(snapshot.get("disable_link_preview")),
        strip_name_mentions=bool(snapshot.get("strip_name_mentions")),
        attach_chat_button=False,
        attach_live_remind_button=bool(snapshot.get("attach_live_remind_button")),
        top_donations=bool(snapshot.get("top_donations")),
        top_donations_template=str(snapshot.get("top_donations_template") or ""),
        custom_buttons=str(snapshot.get("custom_buttons") or "[]"),
        multistream_channels=str(snapshot.get("multistream_channels") or "[]"),
        button_style=str(snapshot.get("button_style") or ""),
        delay_minutes=int(snapshot.get("delay_minutes") or 0),
        suppress_repeat_minutes=prem.suppress_repeat_minutes_for_create(
            twitch_username=str(snapshot.get("twitch_username") or ""),
            is_demo=bool(snapshot.get("is_demo")),
            requested=int(snapshot.get("suppress_repeat_minutes") or 0),
        ),
        repeat_notify_minutes=str(snapshot.get("repeat_notify_minutes") or ""),
        block_overlap=bool(snapshot.get("block_overlap")),
        block_repeat_when_last=bool(snapshot.get("block_repeat_when_last")),
        schedule_reminder_minutes=int(snapshot.get("schedule_reminder_minutes") or 0),
        schedule_reminder_configured=bool(snapshot.get("schedule_reminder_configured")),
        schedule_reminder_block_repeats=bool(
            snapshot.get("schedule_reminder_block_repeats")
        ),
        ignore_keywords=str(snapshot.get("ignore_keywords") or ""),
        category_filter=str(snapshot.get("category_filter") or ""),
        use_global_ignore=bool(snapshot.get("use_global_ignore")),
        image_file_id=snapshot.get("image_file_id") or None,
        image_position=str(snapshot.get("image_position") or ""),
        enabled=enabled,
        from_twitch_sync=bool(snapshot.get("from_twitch_sync")),
        from_watch_suggest=bool(snapshot.get("from_watch_suggest")),
        category_watch_prefs=str(snapshot.get("category_watch_prefs") or ""),
        release_watch_prefs=str(snapshot.get("release_watch_prefs") or ""),
        notify_on_live=bool(snapshot.get("notify_on_live", True)),
        notify_on_end=bool(snapshot.get("notify_on_end")),
        notify_on_category_change=bool(snapshot.get("notify_on_category_change")),
        notify_on_collab=bool(snapshot.get("notify_on_collab"))
        and bool(str(snapshot.get("collab_message_template") or "").strip()),
        collab_message_template=str(snapshot.get("collab_message_template") or ""),
        collab_edit_previous=bool(snapshot.get("collab_edit_previous"))
        and bool(snapshot.get("notify_on_collab"))
        and bool(str(snapshot.get("collab_message_template") or "").strip()),
        notify_on_drops=bool(snapshot.get("notify_on_drops")),
        drops_game_id=str(snapshot.get("drops_game_id") or ""),
        delete_other_alerts=False,
        pin_message=bool(snapshot.get("pin_message")),
        is_demo=bool(snapshot.get("is_demo")),
        notify_on_schedule_cancel=bool(snapshot.get("notify_on_schedule_cancel")),
        schedule_cancel_template=str(snapshot.get("schedule_cancel_template") or ""),
        use_stream_defaults=bool(snapshot.get("use_stream_defaults")),
        end_stream_stats=bool(snapshot.get("end_stream_stats")),
        end_edit_live_alert=bool(snapshot.get("end_edit_live_alert"))
        and bool(snapshot.get("notify_on_end")),
        manual_template=bool(snapshot.get("manual_template")),
    )


async def on_edit_change_type_click(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not _sub_in_current_mode(sub, owner_id):
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    current = _alert_type_from_sub(sub)
    if not _other_alert_types(current):
        await query.answer(t("edit_change_type_cancelled", lang), show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(
        t("edit_change_type_pick", lang),
        reply_markup=_edit_alert_type_pick_keyboard(
            sub_id,
            lang,
            mode="change",
            current_type=current,
        ),
    )


async def on_edit_copy_click(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not _sub_in_current_mode(sub, owner_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    if len(_subs_for_owner(db, owner_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        await query.edit_message_text(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        )
        return
    enabled = await prem.may_enable_subscription_async(
        context.bot, db, owner_id, twitch_username=sub.twitch_username
    )
    if enabled and not await prem.alert_type_entitled(
        context.bot, db, owner_id, sub
    ):
        enabled = False
    snapshot = _subscription_cart_snapshot(sub)
    snapshot["enabled"] = enabled
    snapshot["is_demo"] = demo_mode.is_active(owner_id)
    new_id = _add_subscription_from_snapshot(db, owner_id, snapshot, enabled=enabled)
    sub_num = _owner_sub_number(db, owner_id, new_id)
    text = t(
        "edit_copied",
        lang,
        sub_id=sub_num,
        username=sub.twitch_username,
    )
    if not enabled:
        text += "\n" + t(
            "created_paused_note",
            lang,
            kind=t("paused_kind_copy", lang),
            limit=prem.free_active_limit(),
        )
    await query.edit_message_text(text)


async def on_edit_copy_change_click(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    sub_id = int(query.data.split(":")[1])
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not _sub_in_current_mode(sub, owner_id):
        await query.answer()
        await query.edit_message_text(t("sub_not_found", lang))
        return
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    if len(_subs_for_owner(db, owner_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        await query.answer()
        await query.edit_message_text(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        )
        return
    current = _alert_type_from_sub(sub)
    if not _other_alert_types(current):
        await query.answer(t("edit_copy_cancelled", lang), show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(
        t("edit_copy_change_pick", lang),
        reply_markup=_edit_alert_type_pick_keyboard(
            sub_id,
            lang,
            mode="copy",
            current_type=current,
        ),
    )


async def on_edit_test_alert_click(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """«Send test alert» in the edit menu — deliver to the saved destination."""
    query = update.callback_query
    if query is None or not query.data:
        return
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    try:
        sub_id = int(query.data.split(":")[1])
    except (IndexError, TypeError, ValueError):
        await query.answer()
        return
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not _sub_in_current_mode(sub, owner_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    from handlers.delivery import subscription_allows_setup_test

    if not sub.destination_ready() or not subscription_allows_setup_test(sub):
        await query.answer(t("setup_test_failed", lang), show_alert=True)
        return
    from handlers.wizard import deliver_test_alert

    await deliver_test_alert(update, context, db, sub, lang=lang)


async def on_edit_type_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    owner_id = query.from_user.id
    lang = _user_lang(context, owner_id)
    parts = query.data.split(":")
    if len(parts) != 4:
        return
    mode, sub_id_raw, new_type = parts[1], parts[2], parts[3]
    if mode not in ("change", "copy") or new_type not in _EDIT_ALERT_TYPE_ORDER:
        return
    try:
        sub_id = int(sub_id_raw)
    except (TypeError, ValueError):
        return
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, owner_id)
    if not sub or not _sub_in_current_mode(sub, owner_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return
    if _alert_type_from_sub(sub) == new_type:
        return
    twitch: TwitchClient = context.application.bot_data["twitch"]
    block = await _alert_type_allowed(
        context.bot, db, owner_id, sub, new_type, twitch=twitch
    )
    if block == "premium":
        from premium_handlers import send_premium_screen

        await query.edit_message_text(
            t("premium_gate", lang, action=t("premium_gate_action_cancel", lang))
        )
        await send_premium_screen(
            context.bot,
            owner_id,
            lang,
            db,
            update=update,
            context=context,
            source="alert_type",
            feature="alert_types",
        )
        return
    if block == "no_schedule":
        await query.edit_message_text(t("alert_type_no_schedule", lang))
        return
    if block == "drops_type":
        await query.edit_message_text(t("drops_type_change_unsupported", lang))
        return
    if block == "game_type":
        await query.edit_message_text(t("game_type_change_unsupported", lang))
        return
    if block == "release_type":
        await query.edit_message_text(t("release_type_change_unsupported", lang))
        return
    if block == "giveaway_watch_type":
        await query.edit_message_text(
            t("giveaway_watch_type_change_unsupported", lang)
        )
        return

    snapshot = migrate_sub_fields_for_alert_type(
        _subscription_cart_snapshot(sub), new_type
    )
    if mode == "change":
        if not db.update_subscription(
            sub_id, owner_id, **_type_migration_kwargs(snapshot)
        ):
            await query.edit_message_text(t("sub_not_found", lang))
            return
        await query.edit_message_text(
            t(
                "edit_type_changed",
                lang,
                alert_type=_alert_type_label(new_type, lang),
            )
        )
        return

    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    if len(_subs_for_owner(db, owner_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        await query.edit_message_text(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        )
        return
    enabled = await prem.may_enable_subscription_async(
        context.bot, db, owner_id, twitch_username=sub.twitch_username
    )
    snapshot["enabled"] = enabled
    snapshot["is_demo"] = demo_mode.is_active(owner_id)
    new_id = _add_subscription_from_snapshot(db, owner_id, snapshot, enabled=enabled)
    sub_num = _owner_sub_number(db, owner_id, new_id)
    text = t(
        "edit_copied",
        lang,
        sub_id=sub_num,
        username=sub.twitch_username,
    )
    if not enabled:
        text += "\n" + t(
            "created_paused_note",
            lang,
            kind=t("paused_kind_copy", lang),
            limit=prem.free_active_limit(),
        )
    await query.edit_message_text(text)


async def on_edit_type_pick_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    parts = query.data.split(":")
    if len(parts) != 3:
        return
    mode = parts[1]
    key = "edit_copy_cancelled" if mode == "copy" else "edit_change_type_cancelled"
    await query.edit_message_text(t(key, lang))


def _share_alert_type_label(payload: dict, lang: str) -> str:
    kind = alert_type_from_payload(payload)
    key = {
        "live": "alert_type_live",
        "category": "alert_type_category",
        "upcoming": "alert_type_upcoming",
        "end": "alert_type_end",
        "drops": "alert_type_drops",
        "release": "alert_type_release",
        "giveaway_watch": "alert_type_giveaway_watch",
        "game": "alert_type_game",
    }.get(kind, "alert_type_live")
    return t(key, lang)


def _share_offer_keyboard(lang: str, token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("share_accept", lang),
                    callback_data=f"share_accept:{token}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("share_decline", lang),
                    callback_data="share_decline",
                )
            ],
        ]
    )


def _share_dup_keyboard(lang: str, sub_id: int, token: str) -> InlineKeyboardMarkup:
    """Same labels as channel_dup_keyboard; callbacks stay in the share flow."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("channel_dup_edit", lang),
                    callback_data=f"share_dup:edit:{sub_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("channel_dup_continue", lang),
                    callback_data=f"share_dup:continue:{token}",
                )
            ],
        ]
    )


def _existing_sub_for_twitch(
    db: Database,
    owner_id: int,
    twitch_user_id: str,
    *,
    alert_type: str | None = None,
) -> Subscription | None:
    """Same streamer + same alert type (username alone is not a duplicate)."""
    uid = (twitch_user_id or "").strip()
    if not uid:
        return None
    want = (alert_type or "live").strip() or "live"
    return next(
        (
            s
            for s in _subs_for_owner(db, owner_id)
            if s.twitch_user_id == uid and _alert_type_from_sub(s) == want
        ),
        None,
    )


def _existing_share_dup(
    db: Database, owner_id: int, snapshot: dict
) -> Subscription | None:
    """Match an existing sub that would collide with this share snapshot."""
    kind = alert_type_from_payload(snapshot)
    if kind == "release":
        from db.models import parse_release_watch_prefs

        prefs = parse_release_watch_prefs(
            str(snapshot.get("release_watch_prefs") or "")
        )
        if not prefs:
            return None
        for s in _subs_for_owner(db, owner_id):
            if not is_release_watch_sub(s):
                continue
            other = parse_release_watch_prefs(s.release_watch_prefs)
            if other and other.igdb_game_id == prefs.igdb_game_id:
                return s
        return None
    if kind == "giveaway_watch":
        from db.models import parse_giveaway_watch_prefs

        prefs = parse_giveaway_watch_prefs(
            str(snapshot.get("giveaway_watch_prefs") or "")
        )
        if not prefs:
            return None
        for s in _subs_for_owner(db, owner_id):
            if not is_giveaway_watch_sub(s):
                continue
            other = parse_giveaway_watch_prefs(s.giveaway_watch_prefs)
            if other and other.igdb_game_id == prefs.igdb_game_id:
                return s
        return None
    if kind == "drops":
        gid = str(snapshot.get("drops_game_id") or "").strip()
        if not gid:
            return None
        for s in _subs_for_owner(db, owner_id):
            if is_drops_sub(s) and str(s.drops_game_id or "").strip() == gid:
                return s
        return None
    if kind == "game":
        prefs_raw = str(snapshot.get("category_watch_prefs") or "").strip()
        if not prefs_raw:
            return None
        for s in _subs_for_owner(db, owner_id):
            if (
                is_category_watch_sub(s)
                and str(s.category_watch_prefs or "").strip() == prefs_raw
            ):
                return s
        return None
    return _existing_sub_for_twitch(
        db,
        owner_id,
        str(snapshot.get("twitch_user_id") or ""),
        alert_type=kind,
    )


def _share_clone_snapshot(snapshot: dict, user_id: int) -> dict:
    out = dict(snapshot)
    out["dest_type"] = "dm"
    out["chat_id"] = user_id
    out["thread_id"] = None
    out["discord_webhook"] = ""
    out["delete_previous"] = False
    out["notify_delete_fail"] = False
    out["delete_other_alerts"] = False
    out["pin_message"] = False
    out["from_twitch_sync"] = False
    out["from_watch_suggest"] = False
    out["is_demo"] = False
    kind = alert_type_from_payload(out)
    if kind == "release":
        out["twitch_user_id"] = f"rel:{user_id}:{secrets.token_hex(4)}"
    elif kind == "giveaway_watch":
        out["twitch_user_id"] = f"gvw:{user_id}:{secrets.token_hex(4)}"
    elif kind == "drops":
        out["twitch_user_id"] = f"drops:{user_id}:{secrets.token_hex(4)}"
    elif kind == "game":
        out["twitch_user_id"] = f"cw:{user_id}:{secrets.token_hex(4)}"
        out["from_watch_suggest"] = True
    return out


async def _create_shared_subscription(
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    user_id: int,
    lang: str,
    snapshot: dict,
) -> tuple[int, str]:
    """Create DM clone from share snapshot. Returns (sub_id, confirmation text)."""
    from config import MAX_SUBSCRIPTIONS_PER_OWNER
    from types import SimpleNamespace

    if len(_subs_for_owner(db, user_id)) >= MAX_SUBSCRIPTIONS_PER_OWNER:
        raise ValueError("sub_limit")

    login = str(snapshot.get("twitch_username") or "").strip().lower()
    clone = _share_clone_snapshot(snapshot, user_id)
    clone["twitch_username"] = login
    kind = alert_type_from_payload(clone)
    if kind == "release":
        type_ok = True
    elif kind == "giveaway_watch":
        from handlers.giveaways import giveaways_feature_available

        if not giveaways_feature_available(db, user_id):
            raise ValueError("giveaways_beta_required")
        type_ok = True
    elif kind == "drops":
        from handlers.drops import drops_feature_available

        if not drops_feature_available(db, user_id):
            raise ValueError("drops_beta_required")
        type_ok = True
    else:
        type_ok = await prem.alert_type_entitled(
            context.bot,
            db,
            user_id,
            SimpleNamespace(
                notify_on_live=bool(clone.get("notify_on_live", True)),
                notify_on_end=bool(clone.get("notify_on_end")),
                notify_on_category_change=bool(clone.get("notify_on_category_change")),
                schedule_reminder_configured=bool(
                    clone.get("schedule_reminder_configured")
                ),
                twitch_username=login,
                notify_on_drops=bool(clone.get("notify_on_drops")),
                release_watch_prefs=str(clone.get("release_watch_prefs") or ""),
                giveaway_watch_prefs=str(clone.get("giveaway_watch_prefs") or ""),
            ),
        )
    enabled = type_ok and await prem.may_enable_subscription_async(
        context.bot, db, user_id, twitch_username=login
    )
    clone["enabled"] = enabled
    sub_id = _add_subscription_from_snapshot(db, user_id, clone, enabled=enabled)
    # Preserve display labels for non-channel alerts (add_subscription lowercases login).
    display = str(snapshot.get("twitch_username") or "").strip()
    if kind in ("release", "drops", "game") and display:
        db.update_subscription(
            sub_id, user_id, twitch_username=display, mark_sync_edited=False
        )
    analytics.capture(
        user_id,
        "alert_share_accepted",
        {"sub_id": sub_id, "enabled": enabled, "channel": login, "kind": kind},
        send_feature_flags=True,
    )
    sub_num = _owner_sub_number(db, user_id, sub_id)
    text = t("share_created", lang, sub_id=sub_num, username=display or login or "—")
    if not enabled:
        if not type_ok:
            text += "\n" + t(
                "premium_enable_need_feature",
                lang,
                feature=t(prem.feature_label_key("alert_types"), lang),
            )
        else:
            text += "\n" + t(
                "share_created_paused",
                lang,
                limit=prem.free_active_limit(),
            )
    return sub_id, text


async def on_share_show(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if not _share_enabled(db, user_id):
        await query.answer()
        return
    try:
        sub_id = int(query.data.split(":", 1)[1])
    except (TypeError, ValueError, IndexError):
        await query.answer()
        return
    sub = db.get_subscription(sub_id, user_id)
    if sub is None or not _sub_in_current_mode(sub, user_id):
        await query.answer(t("sub_not_found", lang), show_alert=True)
        return
    bot_username = await _bot_username(context.bot, context.application.bot_data)
    link = _share_link_for_sub(db, user_id, sub, bot_username)
    if not link:
        await query.answer(t("share_invalid", lang), show_alert=True)
        return
    await query.answer()
    await context.bot.send_message(
        user_id,
        t("share_friend_prompt", lang, link=link),
        disable_web_page_preview=True,
    )


async def offer_shared_alert(
    bot,
    db: Database,
    user_id: int,
    lang: str,
    token: str,
) -> None:
    snapshot = db.get_alert_share_snapshot(token)
    if not snapshot:
        await bot.send_message(user_id, t("share_invalid", lang))
        return
    username = str(snapshot.get("twitch_username") or "").strip() or "—"
    await bot.send_message(
        user_id,
        t(
            "share_offer",
            lang,
            username=username,
            alert_type=_share_alert_type_label(snapshot, lang),
        ),
        reply_markup=_share_offer_keyboard(lang, token),
    )


async def on_share_accept(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    token = query.data.split(":", 1)[1]
    db: Database = context.application.bot_data["db"]
    context.user_data.pop("pending_share_token", None)
    snapshot = db.get_alert_share_snapshot(token)
    if not snapshot:
        await query.edit_message_text(t("share_invalid", lang))
        return

    existing = _existing_share_dup(db, user_id, snapshot)
    if existing:
        await query.edit_message_text(
            t("channel_dup_prompt", lang),
            reply_markup=_share_dup_keyboard(lang, existing.id, token),
        )
        return

    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    try:
        _sub_id, text = await _create_shared_subscription(
            context, db, user_id, lang, snapshot
        )
    except ValueError as exc:
        code = str(exc)
        if code == "drops_beta_required":
            await query.edit_message_text(t(code, lang))
            return
        await query.edit_message_text(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        )
        return

    await context.bot.send_message(
        user_id,
        t("menu_subs", lang),
        reply_markup=_subs_kb(lang, db, user_id),
    )
    await context.bot.send_message(user_id, text)
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass


def _force_main_conv_state(
    context: ContextTypes.DEFAULT_TYPE, update: Update, state: int
) -> None:
    """ponytail: group=0 dup-edit cannot return EDIT_REPEAT; set state for next text."""
    conv = context.application.bot_data.get("main_conv")
    if conv is None:
        return
    try:
        key = conv._get_key(update)
    except Exception:
        return
    if key is not None:
        conv._conversations[key] = state


async def on_share_dup_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open the same editor as edit:<id> (game/drops/release ≠ stream options)."""
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    try:
        sub_id = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        return
    db: Database = context.application.bot_data["db"]
    sub = db.get_subscription(sub_id, user_id)
    if not sub or not _sub_in_current_mode(sub, user_id):
        await query.edit_message_text(t("sub_not_found", lang))
        return

    chat_id = reply_chat_id(update)

    if is_drops_sub(sub):
        from handlers.drops import drops_configure_block_reason

        block = await drops_configure_block_reason(context.bot, db, user_id)
        if block:
            await query.edit_message_text(t(block, lang))
            return
        context.user_data.clear()
        context.user_data["edit_sub_id"] = sub_id
        context.user_data["edit_game_cooldown"] = True
        context.user_data["wizard_edit"] = True
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        await context.bot.send_message(
            chat_id,
            t("edit_game_cooldown_prompt", lang),
            reply_markup=_wizard(lang, back=False),
        )
        _force_main_conv_state(context, update, _sub_states()["EDIT_REPEAT"])
        return

    if is_release_watch_sub(sub):
        from handlers.release_watch import edit_release_options_keyboard
        from db.models import parse_release_watch_prefs

        prefs = parse_release_watch_prefs(sub.release_watch_prefs)
        if not prefs:
            await query.edit_message_text(t("sub_not_found", lang))
            return
        await context.bot.send_message(
            chat_id,
            t("menu_subs", lang),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        await context.bot.send_message(
            chat_id,
            t(
                "edit_release_menu",
                lang,
                game=html.escape(prefs.game_name),
                days=prefs.days_before,
            ),
            reply_markup=edit_release_options_keyboard(
                sub_id, lang, date_unknown=prefs.date_unknown
            ),
            parse_mode=ParseMode.HTML,
        )
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return

    if is_giveaway_watch_sub(sub):
        from handlers.giveaway_watch import (
            edit_giveaway_watch_options_keyboard,
            giveaways_feature_available,
        )
        from db.models import parse_giveaway_watch_prefs

        if not giveaways_feature_available(db, user_id):
            await query.edit_message_text(t("giveaways_beta_required", lang))
            return
        prefs = parse_giveaway_watch_prefs(sub.giveaway_watch_prefs)
        if not prefs:
            await query.edit_message_text(t("sub_not_found", lang))
            return
        cut = prefs.deal_cut_min
        discount = (
            t("giveaways_hub_discount", lang, cut=int(cut))
            if cut is not None and 0 <= int(cut) <= 99
            else t("giveaways_hub_discount_off", lang)
        )
        await context.bot.send_message(
            chat_id,
            t("menu_subs", lang),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        await context.bot.send_message(
            chat_id,
            t(
                "edit_giveaway_watch_menu",
                lang,
                game=html.escape(prefs.game_name),
                discount=discount,
            ),
            reply_markup=edit_giveaway_watch_options_keyboard(sub_id, lang),
            parse_mode=ParseMode.HTML,
        )
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return

    if is_category_watch_sub(sub):
        prefs = parse_category_watch_prefs(sub.category_watch_prefs)
        if not prefs:
            await query.edit_message_text(t("sub_not_found", lang))
            return
        await context.bot.send_message(
            chat_id,
            t("menu_subs", lang),
            reply_markup=_subs_kb(lang, db, user_id),
        )
        await context.bot.send_message(
            chat_id,
            _edit_game_menu_text(lang, db, user_id, sub, prefs),
            reply_markup=_edit_game_options_for_sub(sub, lang, prefs),
            parse_mode=ParseMode.HTML,
        )
        try:
            await retire_setup_card(context.bot, query, context)
        except BadRequest:
            pass
        return

    sub_num = _owner_sub_number(db, user_id, sub_id)
    show_adv = await prem.advanced_mode_on(
        context.bot, db, user_id, channel=sub.twitch_username
    )
    edit_text = _edit_menu_text(
        lang,
        sub_id=sub_num,
        username=sub.twitch_username,
        show_advanced=show_adv,
    )
    edit_markup = _edit_options_for_sub(sub, lang, show_advanced=show_adv, db=db)
    await context.bot.send_message(
        chat_id,
        t("menu_subs", lang),
        reply_markup=_subs_kb(lang, db, user_id),
    )
    await context.bot.send_message(
        chat_id,
        edit_text,
        reply_markup=edit_markup,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass


async def on_share_dup_continue(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    token = query.data.split(":", 2)[2]
    db: Database = context.application.bot_data["db"]
    snapshot = db.get_alert_share_snapshot(token)
    if not snapshot:
        await query.edit_message_text(t("share_invalid", lang))
        return

    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    try:
        _sub_id, text = await _create_shared_subscription(
            context, db, user_id, lang, snapshot
        )
    except ValueError as exc:
        code = str(exc)
        if code == "drops_beta_required":
            await query.edit_message_text(t(code, lang))
            return
        await query.edit_message_text(
            t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
        )
        return

    await context.bot.send_message(
        user_id,
        t("menu_subs", lang),
        reply_markup=_subs_kb(lang, db, user_id),
    )
    await context.bot.send_message(user_id, text)
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass


async def on_share_decline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    lang = _user_lang(context, query.from_user.id)
    context.user_data.pop("pending_share_token", None)
    await query.edit_message_text(t("share_declined", lang))


async def on_alert_dup_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open editor for an existing drops/game/release alert after a create-time dup."""
    force = context.user_data.get("alert_dup_force")
    # Release / game wizard early-dup stays in conversation.
    if isinstance(force, dict) and force.get("kind") in (
        "release_wizard",
        "game_wizard",
    ):
        return
    context.user_data.pop("alert_dup_force", None)
    await on_share_dup_edit(update, context)


async def on_alert_dup_continue(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Continue creating another alert despite an existing match (like stream CHANNEL_DUP)."""
    force_peek = context.user_data.get("alert_dup_force")
    if isinstance(force_peek, dict) and force_peek.get("kind") in (
        "release_wizard",
        "giveaway_watch_wizard",
        "game_wizard",
    ):
        return
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    force = context.user_data.pop("alert_dup_force", None)
    try:
        await retire_setup_card(context.bot, query, context)
    except BadRequest:
        pass
    if not isinstance(force, dict):
        return
    kind = str(force.get("kind") or "")
    from config import MAX_SUBSCRIPTIONS_PER_OWNER

    try:
        if kind == "release":
            from db.models import parse_release_watch_prefs
            from handlers.release_watch import create_release_subscription

            prefs = parse_release_watch_prefs(str(force.get("prefs") or ""))
            if not prefs:
                return
            _sub, status = await create_release_subscription(
                context.bot,
                db,
                user_id,
                lang,
                prefs=prefs,
                allow_duplicate=True,
            )
            note = t(status, lang) if status != "sub_limit" else t(
                "sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER
            )
            if status == "release_subscribed_ok" and prefs.date_unknown:
                note = t("release_subscribed_unknown_date", lang)
            await context.bot.send_message(
                user_id, note, reply_markup=_menu(lang, user_id)
            )
        elif kind == "giveaway_watch":
            from db.models import parse_giveaway_watch_prefs
            from handlers.giveaway_watch import create_giveaway_watch_subscription

            prefs = parse_giveaway_watch_prefs(str(force.get("prefs") or ""))
            if not prefs:
                return
            _sub, status = await create_giveaway_watch_subscription(
                context.bot,
                db,
                user_id,
                lang,
                prefs=prefs,
                allow_duplicate=True,
            )
            note = (
                t(status, lang)
                if status != "sub_limit"
                else t("sub_limit", lang, limit=MAX_SUBSCRIPTIONS_PER_OWNER)
            )
            if status == "giveaway_watch_subscribed_paused":
                from config import PREMIUM_FREE_ACTIVE_LIMIT

                note = (
                    f"{t('giveaway_watch_subscribed_ok', lang)}\n"
                    + t(
                        "created_paused_note",
                        lang,
                        kind=t("alert_type_giveaway_watch", lang),
                        limit=PREMIUM_FREE_ACTIVE_LIMIT,
                    )
                )
            await context.bot.send_message(
                user_id, note, reply_markup=_menu(lang, user_id)
            )
        elif kind == "drops":
            from handlers.drops import create_drops_game_subscription

            _sub, status = await create_drops_game_subscription(
                context.bot,
                db,
                user_id,
                lang,
                game_id=str(force.get("game_id") or ""),
                game_name=str(force.get("game_name") or ""),
                campaign_name=str(force.get("campaign_name") or ""),
                twitch=context.application.bot_data.get("twitch"),
                campaign=force.get("campaign")
                if isinstance(force.get("campaign"), dict)
                else None,
                allow_duplicate=True,
            )
            await context.bot.send_message(
                user_id,
                t(
                    status,
                    lang,
                    game=str(force.get("game_name") or ""),
                    drop=str(force.get("campaign_name") or force.get("game_name") or ""),
                    limit=MAX_SUBSCRIPTIONS_PER_OWNER,
                ),
                reply_markup=_menu(lang, user_id),
            )
        elif kind == "game":
            from db.models import parse_category_watch_prefs
            from handlers.watch import create_category_watch_subscription

            prefs = parse_category_watch_prefs(str(force.get("prefs") or ""))
            if not prefs:
                return
            text, _sub, _status = await create_category_watch_subscription(
                context.bot, db, user_id, lang, prefs, allow_duplicate=True
            )
            await context.bot.send_message(
                user_id,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_menu(lang, user_id),
            )
    except Exception:
        logger.exception("alert_dup continue failed kind=%s user=%s", kind, user_id)

