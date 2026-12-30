"""Premium UI, Stars payments, Twitch sub verification."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, ContextTypes

import premium as prem
import demo_mode
import analytics
from bot_helpers import _send_dm_html, with_oauth_legal
from config import twitch_oauth_redirect_uri
from db import Database
from health import create_pending_login_state
from i18n import (
    DEFAULT_LOCALE,
    all_wizard_nav_buttons,
    btn,
    is_menu_button,
    main_menu,
    premium_actions_keyboard,
    premium_cancel_reason_keyboard,
    premium_cancel_reason_other_keyboard,
    premium_early_keyboard,
    premium_features_keyboard,
    premium_get_free_keyboard,
    premium_gift_keyboard,
    premium_label_keyboard,
    premium_month_renew_keyboard,
    premium_owned_keyboard,
    premium_promo_keyboard,
    premium_refund_confirm_keyboard,
    premium_refund_list_keyboard,
    premium_trial_offer_keyboard,
    premium_trial_winback_keyboard,
    t,
)

# Soft Premium intro for brand-new users who have not received an alert yet.
_EARLY_PREMIUM_HOURS = 24


def user_needs_early_premium_soft(db: Database, user_id: int) -> bool:
    """True when Premium menu should soft-introduce free plan first."""
    hist = getattr(db, "list_alert_history", None)
    if callable(hist) and (hist(user_id, limit=1) or []):
        return False
    get_first = getattr(db, "get_user_first_seen", None)
    if not callable(get_first):
        return True
    first = get_first(user_id)
    if first is None:
        return True
    if getattr(first, "tzinfo", None) is None:
        first = first.replace(tzinfo=timezone.utc)
    age_h = (
        datetime.now(timezone.utc) - first.astimezone(timezone.utc)
    ).total_seconds() / 3600.0
    return age_h < _EARLY_PREMIUM_HOURS
from twitch import TwitchClient

logger = logging.getLogger(__name__)


async def _cancel_telegram_star_subscription(
    bot, user_id: int, charge_id: str, *, log_label: str = ""
) -> bool:
    """Stop Stars auto-renew only — never refunds Stars (no refundStarPayment)."""
    try:
        await bot.edit_user_star_subscription(
            user_id=user_id,
            telegram_payment_charge_id=charge_id,
            is_canceled=True,
        )
        return True
    except BadRequest as exc:
        if "subscription_not_modified" in str(exc).lower():
            return True
        logger.exception(
            "edit_user_star_subscription failed user=%s%s",
            user_id,
            f" {log_label}" if log_label else "",
        )
        return False
    except Exception:
        logger.exception(
            "edit_user_star_subscription failed user=%s%s",
            user_id,
            f" {log_label}" if log_label else "",
        )
        return False


# Survives ConversationHandler user_data.clear() (gate → get Premium).
# Mirrored to users.premium_attr_* so Pay after bot restart still has source.
_PREMIUM_ATTR_STORE = "premium_attribution"
_PREMIUM_ATTR_TTL_SEC = 24 * 3600


def _premium_attr_db(context: ContextTypes.DEFAULT_TYPE) -> Database | None:
    db = (context.application.bot_data or {}).get("db")
    return db if db is not None else None


def _premium_attr_props(source: str, feature: str = "") -> dict[str, str]:
    out = {"source": source}
    feat = str(feature or "").strip()
    if feat:
        out["feature"] = feat
    return out


def remember_premium_attribution(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    *,
    source: str,
    feature: str = "",
) -> None:
    """Remember why the user opened Premium (for premium_purchased props)."""
    src = str(source or "").strip()
    if not src:
        return
    feat = str(feature or "").strip()
    store = context.application.bot_data.setdefault(_PREMIUM_ATTR_STORE, {})
    store[int(user_id)] = {
        "source": src,
        "feature": feat,
        "at": time.time(),
    }
    db = _premium_attr_db(context)
    if db is not None:
        db.set_premium_pay_attribution(int(user_id), src, feat)


def peek_premium_attribution(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> dict[str, str]:
    uid = int(user_id)
    store = context.application.bot_data.get(_PREMIUM_ATTR_STORE) or {}
    raw = store.get(uid)
    if isinstance(raw, dict):
        at = float(raw.get("at") or 0)
        if at and (time.time() - at) > _PREMIUM_ATTR_TTL_SEC:
            store.pop(uid, None)
        else:
            source = str(raw.get("source") or "").strip()
            if source:
                return _premium_attr_props(source, str(raw.get("feature") or ""))
            store.pop(uid, None)
    db = _premium_attr_db(context)
    if db is None:
        return {}
    persisted = db.get_premium_pay_attribution(uid)
    if not persisted:
        return {}
    source = str(persisted.get("source") or "").strip()
    if not source:
        return {}
    feat = str(persisted.get("feature") or "").strip()
    store = context.application.bot_data.setdefault(_PREMIUM_ATTR_STORE, {})
    store[uid] = {"source": source, "feature": feat, "at": time.time()}
    return _premium_attr_props(source, feat)


def take_premium_attribution(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> dict[str, str]:
    props = peek_premium_attribution(context, user_id)
    store = context.application.bot_data.get(_PREMIUM_ATTR_STORE)
    if isinstance(store, dict):
        store.pop(int(user_id), None)
    db = _premium_attr_db(context)
    if db is not None:
        db.clear_premium_pay_attribution(int(user_id))
    return props


def _fmt_until(unix: int) -> str:
    # Feature/purchase rows may carry a far-future "no expiry" sentinel; a raw
    # fromtimestamp() would raise "year is out of range". Clamp to year 9999.
    try:
        ts = min(int(unix), 253402300799)
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
    except (ValueError, OverflowError, OSError):
        return "—"


def _has_premium_without_autorenew(
    st: prem.PremiumStatus, *, free_chat: bool = False, label_premium: bool = False
) -> bool:
    """True if any active entitlement is not on Stars auto-renew."""
    if (
        st.permanent
        or st.trial_active
        or st.twitch_active
        or free_chat
        or label_premium
    ):
        return True
    if st.stars_active and st.stars_canceled:
        return True
    now = int(time.time())
    for fid, until in st.features.items():
        if int(until) > now and st.is_feature_canceled(fid):
            return True
    return False


def _premium_feat_pick_text(lang: str, user_id: int) -> str:
    """Premium à la carte: feature select prompt with short explanations."""
    price = prem.stars_feature_price(user_id)
    lines: list[str] = []
    free_limit = prem.free_active_limit()
    for fid in prem.purchasable_feature_ids():
        name = t(prem.feature_label_key(fid), lang, free_limit=free_limit)
        desc = t(prem.feature_desc_key(fid), lang, free_limit=free_limit)
        lines.append(f"• <b>{name}</b>\n{desc}")
    return (
        t("premium_feat_pick", lang, price=price)
        + "\n\n"
        + t("premium_feat_pick_available", lang)
        + "\n\n"
        + "\n\n".join(lines)
    )


def _status_text(
    db: Database,
    user_id: int,
    lang: str,
    *,
    free_chat: bool = False,
    label_premium: bool = False,
    force_free: bool = False,
) -> str:
    if force_free:
        return t("premium_status_none", lang)
    prem.ensure_trial_expired(db, user_id)
    st = prem.get_status(db, user_id)
    channel = prem.twitch_channel_login()
    if st.permanent:
        body = t("premium_status_permanent", lang)
    else:
        parts: list[str] = []
        if st.trial_active:
            parts.append(t("premium_status_trial", lang, until=_fmt_until(st.trial_until)))
        if st.stars_active:
            until = _fmt_until(st.stars_until)
            key = (
                "premium_status_stars_canceled"
                if st.stars_canceled
                else "premium_status_stars"
            )
            parts.append(t(key, lang, until=until))
        if st.twitch_active:
            parts.append(t("premium_status_twitch", lang, channel=channel))
        if parts:
            body = "\n".join(parts)
        else:
            active_feats = [
                (fid, until)
                for fid, until in st.features.items()
                if until > int(time.time())
            ]
            if active_feats:
                lines = []
                for fid, until in sorted(active_feats, key=lambda x: x[0]):
                    name = t(
                        prem.feature_label_key(fid),
                        lang,
                        free_limit=prem.free_active_limit(),
                    )
                    key = (
                        "premium_feat_line_canceled"
                        if st.is_feature_canceled(fid)
                        else "premium_feat_line"
                    )
                    lines.append(
                        t(key, lang, name=name, until=_fmt_until(until))
                    )
                body = t("premium_status_features", lang, features="\n".join(lines))
            elif free_chat:
                body = t("premium_status_permanent", lang)
            elif label_premium:
                body = t("premium_status_label", lang)
            else:
                body = t("premium_status_none", lang)
    if _has_premium_without_autorenew(
        st, free_chat=free_chat, label_premium=label_premium
    ):
        body = body + "\n" + t("premium_buy_after_current", lang)
    debt = prem.refund_surcharge_total(db, user_id)
    if debt > 0:
        body = body + "\n" + t("premium_status_surcharge", lang, stars=debt)
    return body


def premium_benefits_text(lang: str) -> str:
    """Shared Premium benefit list (full plan screen + à la carte feature names)."""
    free_limit = prem.free_active_limit()
    main = [
        f"• {t(prem.feature_label_key(fid), lang, free_limit=free_limit)}"
        for fid in prem.purchasable_feature_ids()
        if fid != "advanced_mode"
    ]
    main.append(f"• {t('premium_channel_benefit', lang)}")
    return "\n".join(
        [
            t("premium_section_main", lang),
            *main,
            "",
            t("premium_section_advanced", lang),
            t("premium_advanced_settings_list", lang),
        ]
    )


def premium_screen_text(
    db: Database,
    user_id: int,
    lang: str,
    *,
    free_chat: bool = False,
    label_premium: bool = False,
    force_free: bool = False,
) -> str:
    return t(
        "premium_title",
        lang,
        benefits=premium_benefits_text(lang),
        channel=prem.twitch_channel_login(),
        status=_status_text(
            db,
            user_id,
            lang,
            free_chat=free_chat,
            label_premium=label_premium,
            force_free=force_free,
        ),
    )


def _premium_markup(
    db: Database,
    user_id: int,
    lang: str,
    *,
    free_chat: bool,
    force_free: bool,
    label_premium: bool = False,
) -> InlineKeyboardMarkup | None:
    """Action buttons for free / partial UX; cancel when Stars auto-renew is on."""
    from handlers.premium_gift import gift_enabled

    show_gift = gift_enabled(db, user_id)
    if force_free:
        return premium_actions_keyboard(
            lang,
            show_trial=True,
            show_plans=True,
            show_features=True,
            show_owned=False,
            show_gift=show_gift,
            show_refund=False,
            user_id=user_id,
        )
    st = prem.get_status(db, user_id)
    show_refund = prem.user_has_refundable_premium(db, user_id)
    owned_channels = db.list_premium_channels_for_owner(user_id)
    has_owned_channels = bool(owned_channels)
    # Custom 1⭐ (etc.) testers still need pay buttons even with free-chat Premium.
    # Label Premium must keep «Get for free» so the checkbox can be turned off.
    if (
        (st.permanent or free_chat or label_premium)
        and not prem.has_custom_stars_price(user_id)
    ):
        if label_premium and not st.permanent and not free_chat:
            return premium_actions_keyboard(
                lang,
                show_trial=False,
                show_plans=False,
                show_features=False,
                show_owned=has_owned_channels,
                show_gift=show_gift,
                show_refund=show_refund,
                user_id=user_id,
            )
        if show_gift or has_owned_channels or show_refund:
            return premium_actions_keyboard(
                lang,
                show_trial=False,
                show_plans=False,
                show_features=False,
                show_owned=has_owned_channels,
                show_gift=show_gift,
                show_refund=show_refund,
                user_id=user_id,
            )
        return None
    if (
        st.twitch_active
        and not st.stars_active
        and not st.trial_active
        and not st.has_active_features
        and not prem.has_custom_stars_price(user_id)
    ):
        if show_gift or has_owned_channels or show_refund:
            return premium_actions_keyboard(
                lang,
                show_trial=False,
                show_plans=False,
                show_features=False,
                show_owned=has_owned_channels,
                show_gift=show_gift,
                show_refund=show_refund,
                user_id=user_id,
            )
        return None
    # Grace-only Stars still unlocks features but must show renew/pay buttons.
    full = st.has_full_plan and not st.in_stars_grace
    show_owned = bool(
        st.has_active_features
        or (
            st.stars_active
            and st.stars_charge_id
            and not prem.is_lucky_charge(st.stars_charge_id)
        )
        or has_owned_channels
    )
    # Full plans / trial only after first delivered alert (or Stars grace renew).
    has_value = prem.user_has_delivered_alert(db, user_id) or st.in_stars_grace
    # Plans stay visible with à la carte; pay is blocked in the handler until
    # those features expire (see _plan_pay_blocked_by_features_text).
    show_plans = not full and has_value
    show_features = not full
    show_trial = (
        not st.trial_used
        and not full
        and not st.has_active_features
        and not free_chat
        and not label_premium
        and has_value
    )
    return premium_actions_keyboard(
        lang,
        show_trial=show_trial,
        show_plans=show_plans,
        show_features=show_features,
        show_owned=show_owned,
        show_gift=show_gift,
        show_refund=show_refund,
        user_id=user_id,
    )


def _owned_features(st: prem.PremiumStatus) -> list[str]:
    now = int(time.time())
    return sorted(fid for fid, until in st.features.items() if int(until) > now)


def _feat_checkout(
    user_id: int, selected: list[str] | set[str], st: prem.PremiumStatus
) -> tuple[int, int | None, int, int]:
    """(charge_stars, subscription_period|None, prorate_until, monthly_stars)."""
    n = len(selected)
    monthly = prem.stars_feature_price(user_id) * max(1, n)
    charge, period, prorate_until = prem.feature_checkout_stars(
        user_id,
        n,
        anchor_until=prem.feature_billing_anchor_until(st),
    )
    return charge, period, prorate_until, monthly


def _purchase_refund_name(purchase, lang: str) -> str:
    kind = str(getattr(purchase, "kind", "") or "")
    features = str(getattr(purchase, "features", "") or "").strip()
    if kind == "feat":
        from config import PREMIUM_FREE_ACTIVE_LIMIT

        names = []
        for fid in [p.strip() for p in features.split(",") if p.strip()]:
            names.append(
                t(
                    prem.feature_label_key(fid),
                    lang,
                    free_limit=PREMIUM_FREE_ACTIVE_LIMIT,
                )
            )
        name = ", ".join(names) if names else features or t("premium_refund_name_plan", lang)
        return t("premium_refund_name_feat", lang, name=name)
    if kind == "channel":
        return t(
            "premium_refund_name_channel",
            lang,
            channel=features or "—",
        )
    return t(prem.purchase_refund_label_key(kind), lang)


def _refund_list_items(db: Database, user_id: int, lang: str) -> list[tuple[int, str]]:
    items: list[tuple[int, str]] = []
    for row in prem.list_user_refundable_purchases(db, user_id):
        name = _purchase_refund_name(row, lang)
        label = t(
            "premium_refund_item",
            lang,
            name=name,
            stars=int(getattr(row, "stars", 0) or 0),
        )
        items.append((int(row.id), label))
    return items


async def _show_refund_list(query, db: Database, user_id: int, lang: str) -> None:
    items = _refund_list_items(db, user_id, lang)
    if not items:
        await query.edit_message_text(
            t("premium_refund_empty", lang),
            reply_markup=premium_refund_list_keyboard(lang, []),
        )
        return
    await query.edit_message_text(
        t("premium_refund_intro", lang),
        reply_markup=premium_refund_list_keyboard(lang, items),
    )


async def _show_owned_subscriptions(
    query, db: Database, user_id: int, lang: str
) -> None:
    st = prem.get_status(db, user_id)
    lines: list[str] = []
    stars_cancelable = bool(
        st.stars_active
        and st.stars_charge_id
        and not st.stars_canceled
        and not prem.is_lucky_charge(st.stars_charge_id)
    )
    if st.stars_active:
        key = (
            "premium_owned_stars_canceled"
            if st.stars_canceled
            else "premium_owned_stars"
        )
        lines.append(t(key, lang, until=_fmt_until(st.stars_until)))
    feat_ids = _owned_features(st)
    cancelable_feats = [fid for fid in feat_ids if st.feature_cancelable(fid)]
    for fid in feat_ids:
        name = t(
            prem.feature_label_key(fid),
            lang,
            free_limit=prem.free_active_limit(),
        )
        key = (
            "premium_feat_line_canceled"
            if st.is_feature_canceled(fid)
            else "premium_feat_line"
        )
        lines.append(
            t(
                key,
                lang,
                name=name,
                until=_fmt_until(st.feature_until(fid)),
            )
        )
    channels = db.list_premium_channels_for_owner(user_id)
    channel_cancelable: list[tuple[str, str]] = []
    for ch in channels:
        label = ch.display_name or ch.twitch_login
        key = (
            "premium_owned_channel_canceled"
            if ch.canceled
            else "premium_owned_channel"
        )
        lines.append(
            t(key, lang, channel=label, until=_fmt_until(ch.until_unix))
        )
        if ch.charge_id and not ch.canceled:
            channel_cancelable.append((ch.twitch_user_id, label))
    text = (
        t("premium_owned_title", lang, items="\n".join(lines))
        if lines
        else t("premium_owned_empty", lang)
    )
    await query.edit_message_text(
        text,
        reply_markup=premium_owned_keyboard(
            lang,
            stars_cancelable=stars_cancelable,
            feature_ids=cancelable_feats,
            channel_cancelable=channel_cancelable,
        ),
    )


async def send_premium_screen(
    bot,
    user_id: int,
    lang: str,
    db: Database,
    *,
    edit_message=None,
    update=None,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    source: str = "",
    feature: str = "",
) -> None:
    if context is not None and source:
        remember_premium_attribution(
            context, user_id, source=source, feature=feature
        )
        analytics.capture(
            user_id,
            "premium_opened",
            {
                "source": source,
                **({"feature": feature} if feature else {}),
            },
        )
    # Demo: show free-plan screen even if admin has permanent / free-chat Premium.
    force_free = demo_mode.is_active(user_id)
    prem.ensure_trial_expired(db, user_id)
    st = prem.get_status(db, user_id)
    label_premium = False
    if force_free:
        free_chat = False
    elif st.permanent or st.stars_active or st.twitch_active or st.trial_active:
        # Full Premium already in DB — skip getChatMember / label checks.
        free_chat = False
    else:
        free_chat = await prem.is_free_chat_member(bot, user_id)
        if not free_chat:
            label_premium = await prem.is_premium_label_entitled(bot, db, user_id)
    text = premium_screen_text(
        db,
        user_id,
        lang,
        free_chat=free_chat,
        label_premium=label_premium,
        force_free=force_free,
    )
    markup = _premium_markup(
        db,
        user_id,
        lang,
        free_chat=free_chat,
        label_premium=label_premium,
        force_free=force_free,
    )
    if edit_message is not None:
        await edit_message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return
    from bot_helpers import reply_chat_id

    chat_id = reply_chat_id(update) if update is not None else user_id
    await bot.send_message(
        chat_id,
        text,
        reply_markup=markup,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


def _period_alert_count(db: Database, user_id: int) -> int:
    """Alerts delivered in the last 30 days (renew / win-back proof)."""
    from datetime import datetime, timedelta, timezone

    since = datetime.now(timezone.utc) - timedelta(days=30)
    try:
        items = db.list_alert_history(user_id, since=since, limit=500)
        return len(items or [])
    except Exception:
        return 0


def _blocks_plans_until_first_alert(db: Database, user_id: int) -> bool:
    """True when month/year/life/trial must wait for a delivered alert."""
    if _demo_force_free(user_id):
        return False
    st = prem.get_status(db, user_id)
    if st.in_stars_grace:
        return False
    return not prem.user_has_delivered_alert(db, user_id)


async def open_premium_intent_screen(
    bot,
    user_id: int,
    lang: str,
    db: Database,
    *,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    edit_message=None,
    update=None,
    source: str = "",
    feature: str = "",
) -> None:
    """Feature-first Premium entry for gate/browse intent; else full screen."""
    fid = prem.intent_feature_to_purchasable(feature)
    if not fid:
        await send_premium_screen(
            bot,
            user_id,
            lang,
            db,
            edit_message=edit_message,
            update=update,
            context=context,
            source=source,
            feature=feature,
        )
        return
    if context is not None and source:
        remember_premium_attribution(
            context, user_id, source=source, feature=feature or fid
        )
        analytics.capture(
            user_id,
            "premium_opened",
            {"source": source, "feature": feature or fid, "intent": fid},
        )
    prem.ensure_trial_expired(db, user_id)
    st = prem.get_status(db, user_id)
    if _blocks_feature_purchase(db, user_id):
        await send_premium_screen(
            bot,
            user_id,
            lang,
            db,
            edit_message=edit_message,
            update=update,
            context=context,
            source=source,
            feature=feature,
        )
        return
    owned = set() if _demo_force_free(user_id) else set(_owned_features(st))
    if fid in owned:
        await send_premium_screen(
            bot,
            user_id,
            lang,
            db,
            edit_message=edit_message,
            update=update,
            context=context,
            source=source,
            feature=feature,
        )
        return
    selected = {fid}
    if context is not None:
        context.user_data["premium_feat_sel"] = sorted(selected)
    pay_stars = _feat_checkout(user_id, selected, st)[0]
    markup = premium_features_keyboard(
        lang,
        selected,
        user_id=user_id,
        owned=owned,
        pay_stars=pay_stars,
    )
    # Append "all plans" under Back — replace last back row.
    rows = list(markup.inline_keyboard)
    rows.append(
        [
            InlineKeyboardButton(
                btn("premium_intent_all_plans", lang),
                callback_data="premium:feat_back",
            )
        ]
    )
    markup = InlineKeyboardMarkup(rows)
    text = _premium_feat_pick_text(lang, user_id)
    if edit_message is not None:
        await edit_message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )
        return
    from bot_helpers import reply_chat_id

    chat_id = reply_chat_id(update) if update is not None else user_id
    await bot.send_message(
        chat_id,
        text,
        reply_markup=markup,
        parse_mode=ParseMode.HTML,
    )


async def start_feature_invoice(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    feature_ids: list[str],
) -> None:
    """Invoice for one or more à la carte features (gate one-tap / feat_pay)."""
    if _blocks_feature_purchase(
        context.application.bot_data["db"], user_id
    ):
        await query.answer(t("premium_plans_blocked", lang), show_alert=True)
        return
    db: Database = context.application.bot_data["db"]
    st = prem.get_status(db, user_id)
    selected = [
        fid for fid in feature_ids if fid in prem.purchasable_feature_ids()
    ]
    if not selected:
        await query.answer(t("premium_pay_failed", lang), show_alert=True)
        return
    charge, period, prorate_until, monthly = _feat_checkout(user_id, selected, st)
    surcharge = prem.refund_surcharge_for_features(db, user_id, selected)
    await _begin_pay_with_promo(
        query,
        context,
        user_id=user_id,
        lang=lang,
        title=t("premium_pay_feat_title", lang),
        description_key="premium_pay_feat_description",
        description_kwargs={"stars": monthly},
        payload=prem.invoice_payload(user_id, "feat", selected),
        stars=charge,
        kind="feat",
        surcharge_stars=surcharge,
        subscription_period=period,
        prorate_until=prorate_until,
    )


async def open_premium_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot import _user_lang
    from bot_helpers import reply_chat_id
    from config import show_premium_ui

    if not show_premium_ui():
        return
    user_id = update.effective_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    if user_needs_early_premium_soft(db, user_id):
        analytics.capture(
            user_id,
            "premium_early_soft_shown",
            {"source": "menu"},
        )
        await context.bot.send_message(
            reply_chat_id(update),
            t("premium_early_soft", lang, limit=prem.free_active_limit()),
            reply_markup=premium_early_keyboard(lang),
            disable_web_page_preview=True,
        )
        return
    await send_premium_screen(
        context.bot,
        user_id,
        lang,
        db,
        update=update,
        context=context,
        source="menu",
    )


async def on_premium_early(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot import _user_lang
    from bot_helpers import _menu, reply_chat_id

    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    action = (query.data or "").split(":", 1)[-1]
    if action == "continue":
        analytics.capture(user_id, "premium_early_soft_continue", {})
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        await send_premium_screen(
            context.bot,
            user_id,
            lang,
            db,
            update=update,
            context=context,
            source="menu_early",
        )
        return
    analytics.capture(user_id, "premium_early_soft_back", {})
    try:
        await query.edit_message_text(t("premium_early_soft_back_ack", lang))
    except BadRequest:
        pass
    await context.bot.send_message(
        reply_chat_id(update),
        t("menu_main", lang),
        reply_markup=_menu(lang, user_id),
    )


def _attribution_for_payment(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    parsed: prem.ParsedInvoice,
) -> dict[str, str]:
    """Prefer in-memory attribution; fall back to tokens baked into the invoice."""
    attr = take_premium_attribution(context, user_id)
    if attr.get("source"):
        return attr
    if parsed.source:
        out = {"source": parsed.source}
        if parsed.source_feature:
            out["feature"] = parsed.source_feature
        return out
    return {}


_PENDING_PAY = "premium_pending_pay"
_AWAITING_PROMO = "premium_awaiting_promo"
_AWAITING_CANCEL_REASON = "premium_awaiting_cancel_reason"
_CANCEL_REASON_TEXT_MAX = 500


async def _execute_premium_cancel(
    *,
    bot,
    db: Database,
    user_id: int,
    kind: str,
    target: str,
) -> tuple[str | None, str]:
    """Stop Stars auto-renew. Returns (until_display, error_i18n_key)."""
    st = prem.get_status(db, user_id)
    if kind == "stars":
        if (
            not st.stars_charge_id
            or not st.stars_active
            or prem.is_lucky_charge(st.stars_charge_id)
        ):
            return None, "premium_cancel_none"
        ok = await _cancel_telegram_star_subscription(
            bot, user_id, st.stars_charge_id
        )
        if not ok:
            return None, "premium_cancel_failed"
        db.set_premium_stars_canceled(user_id, True)
        return _fmt_until(st.stars_until), ""
    if kind == "feat":
        fid = target
        if not st.feature_active(fid):
            return None, "premium_cancel_none"
        charge_id = st.feature_charge_id(fid)
        if charge_id and not prem.is_lucky_charge(charge_id):
            ok = await _cancel_telegram_star_subscription(
                bot, user_id, charge_id, log_label=f"feat={fid}"
            )
            if not ok:
                return None, "premium_cancel_failed"
        db.set_premium_feature_canceled(user_id, fid)
        return _fmt_until(st.feature_until(fid)), ""
    if kind == "channel":
        ch = db.get_premium_channel(target)
        if (
            ch is None
            or int(ch.owner_telegram_id) != int(user_id)
            or not ch.is_active()
        ):
            return None, "premium_cancel_none"
        if ch.charge_id and not prem.is_lucky_charge(ch.charge_id):
            ok = await _cancel_telegram_star_subscription(
                bot,
                user_id,
                ch.charge_id,
                log_label=f"channel={ch.twitch_login}",
            )
            if not ok:
                return None, "premium_cancel_failed"
        db.set_premium_channel_canceled(target, True)
        return _fmt_until(ch.until_unix), ""
    return None, "premium_cancel_none"


def _capture_cancel_reason(
    user_id: int,
    *,
    reason: str,
    kind: str,
    target: str,
    reason_text: str = "",
) -> None:
    props: dict = {
        "reason": reason,
        "kind": kind,
        "target": target,
        "lucky": False,
    }
    text = str(reason_text or "").strip()
    if text:
        props["reason_text"] = text[:_CANCEL_REASON_TEXT_MAX]
    analytics.capture(user_id, "premium_cancel_reason", props)


async def _send_invoice_link(
    query,
    *,
    title: str,
    description: str,
    payload: str,
    stars: int,
    lang: str,
    subscription_period: int | None = None,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    user_id: int | None = None,
    kind: str = "",
    surcharge_stars: int = 0,
    promo_code: str = "",
    promo_percent: int = 0,
    prorate_until: int = 0,
) -> None:
    attr: dict[str, str] = {}
    if context is not None and user_id is not None:
        attr = peek_premium_attribution(context, user_id)
        payload = prem.attach_invoice_attribution(
            payload, attr.get("source", ""), attr.get("feature", "")
        )
    if promo_code:
        payload = prem.attach_invoice_promo(payload, promo_code)
    base = max(1, int(stars))
    if promo_percent > 0:
        base = prem.apply_stars_discount(base, promo_percent)
    extra = max(0, int(surcharge_stars or 0))
    total = max(1, base + extra)
    desc = description
    if promo_percent > 0:
        desc = (
            f"{description}\n"
            f"{t('premium_promo_applied', lang, percent=promo_percent, stars=base)}"
        )
    if int(prorate_until or 0) > 0:
        desc = (
            f"{desc}\n"
            f"{t('premium_pay_prorate_note', lang, stars=base, until=_fmt_until(int(prorate_until)))}"
        )
    if extra > 0:
        desc = f"{desc}\n{t('premium_pay_surcharge_note', lang, stars=extra)}"
    prices = [LabeledPrice(title, total)]
    kwargs: dict = {
        "title": title,
        "description": desc,
        "payload": payload,
        "provider_token": "",
        "currency": "XTR",
        "prices": prices,
    }
    # Promo / mid-cycle à-la-carte proration = one-shot only. Telegram renews
    # Stars subs at the invoice price, so a discounted subscription_period
    # would lock in the discount forever.
    period = None if promo_percent > 0 or int(prorate_until or 0) > 0 else subscription_period
    if period is not None:
        kwargs["subscription_period"] = period
    try:
        link = await query.get_bot().create_invoice_link(**kwargs)
    except Exception:
        logger.exception("create_invoice_link failed payload=%s", payload)
        await query.edit_message_text(t("premium_pay_failed", lang))
        return
    if context is not None and user_id is not None:
        props: dict = {
            "kind": kind or "unknown",
            "stars": total,
            "subscription_period": int(period or 0),
            "surcharge_stars": extra,
            "promo_code": promo_code or "",
            "promo_percent": int(promo_percent or 0),
        }
        props.update(attr)
        analytics.capture(user_id, "premium_pay_started", props)
        db = (context.application.bot_data or {}).get("db")
        if (
            db is not None
            and prem.user_has_delivered_alert(db, int(user_id))
            and callable(getattr(db, "set_premium_pay_started", None))
        ):
            db.set_premium_pay_started(
                int(user_id),
                kind=str(kind or "unknown"),
                at_unix=int(time.time()),
            )
    from i18n import premium_invoice_link_keyboard

    await query.edit_message_text(
        t("premium_pay_link", lang),
        reply_markup=premium_invoice_link_keyboard(
            lang, pay_label=btn("premium_pay", lang), pay_url=link
        ),
    )


async def _begin_pay_with_promo(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    title: str,
    description_key: str,
    description_kwargs: dict | None = None,
    payload: str,
    stars: int,
    kind: str,
    surcharge_stars: int = 0,
    subscription_period: int | None = None,
    prorate_until: int = 0,
) -> None:
    """Show promo-code step when applicable; otherwise create the Stars invoice."""
    desc_kwargs = dict(description_kwargs or {})
    context.user_data[_PENDING_PAY] = {
        "title": title,
        "description_key": description_key,
        "description_kwargs": desc_kwargs,
        "payload": payload,
        "stars": int(stars),
        "monthly_stars": int(desc_kwargs.get("stars") or stars),
        "kind": kind,
        "surcharge_stars": int(surcharge_stars or 0),
        "subscription_period": subscription_period,
        "prorate_until": int(prorate_until or 0),
    }
    context.user_data.pop(_AWAITING_PROMO, None)
    db: Database = context.application.bot_data["db"]
    if not prem.has_applicable_promo_for_user(db, user_id, kind):
        await _finish_pending_pay(query, context, user_id=user_id, lang=lang)
        return
    await query.edit_message_text(
        t("premium_promo_prompt", lang),
        reply_markup=premium_promo_keyboard(lang),
    )


async def _finish_pending_pay(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    lang: str,
    promo_code: str = "",
    promo_percent: int = 0,
) -> None:
    pending = context.user_data.pop(_PENDING_PAY, None)
    context.user_data.pop(_AWAITING_PROMO, None)
    if not isinstance(pending, dict):
        await query.edit_message_text(t("premium_pay_failed", lang))
        return
    stars = int(pending.get("stars") or 0)
    billed = (
        prem.apply_stars_discount(stars, promo_percent) if promo_percent > 0 else stars
    )
    desc_key = str(pending.get("description_key") or "")
    desc_kwargs = dict(pending.get("description_kwargs") or {})
    # Tariff line keeps the monthly list price; invoice amount may be prorated.
    monthly = int(pending.get("monthly_stars") or 0)
    desc_kwargs["stars"] = monthly if monthly > 0 else billed
    description = t(desc_key, lang, **desc_kwargs) if desc_key else ""
    await _send_invoice_link(
        query,
        title=str(pending.get("title") or ""),
        description=description,
        payload=str(pending.get("payload") or ""),
        stars=stars,
        lang=lang,
        subscription_period=pending.get("subscription_period"),
        context=context,
        user_id=user_id,
        kind=str(pending.get("kind") or ""),
        surcharge_stars=int(pending.get("surcharge_stars") or 0),
        promo_code=promo_code,
        promo_percent=promo_percent,
        prorate_until=int(pending.get("prorate_until") or 0),
    )


def _demo_force_free(user_id: int) -> bool:
    """Demo shows free Premium UI; purchase checks must match that screen."""
    return demo_mode.is_active(user_id)


def _blocks_plan_purchase(db: Database, user_id: int) -> bool:
    if _demo_force_free(user_id):
        return False
    st = prem.get_status(db, user_id)
    # Grace-only Stars must still allow renew / pay.
    if st.in_stars_grace:
        return bool(st.has_active_features)
    return st.has_full_plan or st.has_active_features


def _plan_pay_blocked_by_features_text(
    lang: str, st: prem.PremiumStatus
) -> str | None:
    """Explain why full-plan pay is blocked while à la carte is active."""
    now = int(time.time())
    lines: list[str] = []
    max_until = 0
    any_autorenew = False
    free_limit = prem.free_active_limit()
    for fid, until in sorted(st.features.items(), key=lambda x: x[0]):
        u = int(until or 0)
        if u <= now:
            continue
        max_until = max(max_until, u)
        name = t(prem.feature_label_key(fid), lang, free_limit=free_limit)
        if st.is_feature_canceled(fid):
            lines.append(t("premium_feat_line_canceled", lang, name=name, until=_fmt_until(u)))
        else:
            any_autorenew = True
            lines.append(t("premium_feat_line", lang, name=name, until=_fmt_until(u)))
    if not lines or max_until <= 0:
        return None
    text = t(
        "premium_plans_blocked_features",
        lang,
        features="\n".join(lines),
        until=_fmt_until(max_until),
    )
    if any_autorenew:
        text = f"{text}\n\n{t('premium_plans_blocked_features_renew', lang)}"
    return text


def _blocks_feature_purchase(db: Database, user_id: int) -> bool:
    if _demo_force_free(user_id):
        return False
    return prem.get_status(db, user_id).has_full_plan


async def on_premium_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from bot import _user_lang
    from config import show_premium_ui

    query = update.callback_query
    if not show_premium_ui():
        await query.answer()
        return
    data = query.data or ""
    user_id = query.from_user.id
    lang = _user_lang(context, user_id)
    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]

    # Feature multi-select toggles
    if data.startswith("premium:feat_toggle:"):
        if _blocks_feature_purchase(db, user_id):
            await query.answer(t("premium_plans_blocked", lang), show_alert=True)
            return
        st = prem.get_status(db, user_id)
        fid = data.split(":", 2)[2]
        owned = set(_owned_features(st))
        if fid in owned and not _demo_force_free(user_id):
            await query.answer(t("premium_feat_owned", lang), show_alert=True)
            return
        await query.answer()
        selected: set[str] = set(context.user_data.get("premium_feat_sel") or [])
        if fid in selected:
            selected.discard(fid)
        else:
            if fid in prem.purchasable_feature_ids():
                selected.add(fid)
        context.user_data["premium_feat_sel"] = sorted(selected)
        pay_stars = (
            _feat_checkout(user_id, selected, st)[0] if selected else None
        )
        await query.edit_message_text(
            _premium_feat_pick_text(lang, user_id),
            reply_markup=premium_features_keyboard(
                lang,
                selected,
                user_id=user_id,
                owned=owned if not _demo_force_free(user_id) else set(),
                pay_stars=pay_stars,
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    if data in ("premium:feat_back", "premium:restore_pay"):
        await query.answer()
        context.user_data.pop("premium_feat_sel", None)
        await send_premium_screen(context.bot, user_id, lang, db, edit_message=query.message)
        return

    if data == "premium:gift":
        from handlers.premium_gift import gift_enabled

        if not gift_enabled(db, user_id):
            await query.answer()
            return
        await query.answer()
        await query.edit_message_text(
            t("premium_gift_intro", lang),
            reply_markup=premium_gift_keyboard(lang, user_id=user_id),
            parse_mode=ParseMode.HTML,
        )
        return

    if data in ("premium:gift_month", "premium:gift_year", "premium:gift_life"):
        from handlers.premium_gift import gift_enabled

        if not gift_enabled(db, user_id):
            await query.answer()
            return
        await query.answer()
        gift_kind = data.split(":", 1)[1]
        plan = prem.gift_plan_kind(gift_kind) or "month"
        if plan == "year":
            stars = prem.stars_year_price(user_id)
            title = t("premium_gift_pay_year_title", lang)
            desc_key = "premium_gift_pay_year_description"
        elif plan == "life":
            stars = prem.stars_lifetime_price(user_id)
            title = t("premium_gift_pay_life_title", lang)
            desc_key = "premium_gift_pay_life_description"
        else:
            stars = prem.stars_price(user_id)
            title = t("premium_gift_pay_month_title", lang)
            desc_key = "premium_gift_pay_month_description"
        surcharge = prem.refund_surcharge_for_plan(db, user_id)
        await _begin_pay_with_promo(
            query,
            context,
            user_id=user_id,
            lang=lang,
            title=title,
            description_key=desc_key,
            payload=prem.invoice_payload(user_id, gift_kind),
            stars=stars,
            kind=gift_kind,
            surcharge_stars=surcharge,
            subscription_period=None,
        )
        return

    if data == "premium:owned":
        await query.answer()
        await _show_owned_subscriptions(query, db, user_id, lang)
        return

    if data == "premium:refund":
        await query.answer()
        await _show_refund_list(query, db, user_id, lang)
        return

    if data.startswith("premium:refund_pick:"):
        try:
            purchase_id = int(data.split(":", 2)[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        purchase = db.get_premium_purchase_by_id(purchase_id)
        if (
            purchase is None
            or int(purchase.user_id) != int(user_id)
            or not prem.purchase_within_user_refund_window(purchase)
        ):
            await query.answer(t("premium_refund_none", lang), show_alert=True)
            return
        await query.answer()
        name = _purchase_refund_name(purchase, lang)
        await query.edit_message_text(
            t("premium_refund_confirm", lang, name=name),
            reply_markup=premium_refund_confirm_keyboard(lang, purchase_id),
        )
        return

    if data.startswith("premium:refund_no:"):
        await query.answer()
        await query.edit_message_text(t("premium_refund_aborted", lang))
        return

    if data.startswith("premium:refund_yes:"):
        try:
            purchase_id = int(data.split(":", 2)[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        purchase = db.get_premium_purchase_by_id(purchase_id)
        if (
            purchase is None
            or int(purchase.user_id) != int(user_id)
            or not prem.purchase_within_user_refund_window(purchase)
        ):
            await query.answer(t("premium_refund_none", lang), show_alert=True)
            return
        charge_id = str(purchase.charge_id or "").strip()
        if not charge_id:
            await query.answer(t("premium_refund_none", lang), show_alert=True)
            return
        await query.answer()
        # Mark before API so refunded_payment skips leftover-days surcharge.
        db.set_premium_purchase_user_refund(charge_id, user_refund=True)
        try:
            await context.bot.refund_star_payment(
                user_id=int(user_id),
                telegram_payment_charge_id=charge_id,
            )
        except Exception:
            db.set_premium_purchase_user_refund(charge_id, user_refund=False)
            logger.exception(
                "refund_star_payment failed user=%s charge=%s",
                user_id,
                charge_id[:24],
            )
            await query.edit_message_text(t("premium_refund_failed", lang))
            return
        try:
            await context.bot.edit_user_star_subscription(
                user_id=int(user_id),
                telegram_payment_charge_id=charge_id,
                is_canceled=True,
            )
        except Exception:
            logger.info(
                "edit_user_star_subscription after user refund skipped user=%s",
                user_id,
                exc_info=True,
            )
        revoked = prem.revoke_premium_for_charge(db, int(user_id), charge_id)
        analytics.capture(
            int(user_id),
            "premium_user_refund",
            {
                "charge_id": charge_id,
                "purchase_id": purchase_id,
                "kind": purchase.kind,
                "stars": int(purchase.stars or 0),
                "revoked": revoked,
            },
        )
        await query.edit_message_text(t("premium_refund_done", lang))
        return

    if data.startswith("premium:cancel_feat:"):
        fid = data.split(":", 2)[2]
        st = prem.get_status(db, user_id)
        if not st.feature_active(fid):
            await query.answer(t("premium_cancel_none", lang), show_alert=True)
            return
        if st.is_feature_canceled(fid):
            await query.answer(
                t(
                    "premium_cancel_done",
                    lang,
                    until=_fmt_until(st.feature_until(fid)),
                ),
                show_alert=True,
            )
            return
        await query.answer()
        await query.edit_message_text(
            t("premium_cancel_reason_ask", lang),
            reply_markup=premium_cancel_reason_keyboard(
                lang, kind="feat", target=fid
            ),
        )
        return

    if data.startswith("premium:cancel_channel:"):
        tid = data.split(":", 2)[2]
        ch = db.get_premium_channel(tid)
        if (
            ch is None
            or int(ch.owner_telegram_id) != int(user_id)
            or not ch.is_active()
        ):
            await query.answer(t("premium_cancel_none", lang), show_alert=True)
            return
        if ch.canceled:
            await query.answer(
                t(
                    "premium_cancel_done",
                    lang,
                    until=_fmt_until(ch.until_unix),
                ),
                show_alert=True,
            )
            return
        await query.answer()
        await query.edit_message_text(
            t("premium_cancel_reason_ask", lang),
            reply_markup=premium_cancel_reason_keyboard(
                lang, kind="channel", target=tid
            ),
        )
        return

    if data.startswith("premium:cancel_reason:"):
        # premium:cancel_reason:{kind}:{target}:{reason}
        parts = data.split(":")
        if len(parts) < 5:
            await query.answer()
            return
        kind = parts[2]
        target = parts[3]
        reason = parts[4]
        if reason == "back_ask":
            await query.answer()
            context.user_data.pop(_AWAITING_CANCEL_REASON, None)
            await query.edit_message_text(
                t("premium_cancel_reason_ask", lang),
                reply_markup=premium_cancel_reason_keyboard(
                    lang, kind=kind, target=target
                ),
            )
            return
        if reason == "other":
            await query.answer()
            context.user_data[_AWAITING_CANCEL_REASON] = {
                "kind": kind,
                "target": target,
            }
            await query.edit_message_text(
                t("premium_cancel_reason_other_ask", lang),
                reply_markup=premium_cancel_reason_other_keyboard(
                    lang, kind=kind, target=target
                ),
            )
            return
        if reason == "other_skip":
            reason = "other"
            reason_text = ""
        elif reason == "skip":
            reason_text = ""
        elif reason in ("price", "no_value", "temporary"):
            reason_text = ""
        else:
            await query.answer()
            return
        await query.answer()
        context.user_data.pop(_AWAITING_CANCEL_REASON, None)
        until_txt, err = await _execute_premium_cancel(
            bot=context.bot,
            db=db,
            user_id=user_id,
            kind=kind,
            target=target,
        )
        if err:
            await query.edit_message_text(t(err, lang))
            return
        _capture_cancel_reason(
            user_id,
            reason=reason,
            kind=kind,
            target=target,
            reason_text=reason_text,
        )
        await query.edit_message_text(
            t("premium_cancel_done", lang, until=until_txt or "")
        )
        return

    if data == "premium:feat_pay":
        if _blocks_feature_purchase(db, user_id):
            await query.answer(t("premium_plans_blocked", lang), show_alert=True)
            return
        st = prem.get_status(db, user_id)
        owned = set() if _demo_force_free(user_id) else set(_owned_features(st))
        selected = [
            f
            for f in (context.user_data.get("premium_feat_sel") or [])
            if f in prem.purchasable_feature_ids() and f not in owned
        ]
        if not selected:
            await query.answer(t("premium_pay_failed", lang), show_alert=True)
            return
        await query.answer()
        total, period, prorate_until, monthly = _feat_checkout(user_id, selected, st)
        surcharge = prem.refund_surcharge_for_features(db, user_id, selected)
        await _begin_pay_with_promo(
            query,
            context,
            user_id=user_id,
            lang=lang,
            title=t("premium_pay_feat_title", lang),
            description_key="premium_pay_feat_description",
            description_kwargs={"stars": monthly},
            payload=prem.invoice_payload(user_id, "feat", selected),
            stars=total,
            kind="feat",
            surcharge_stars=surcharge,
            subscription_period=period,
            prorate_until=prorate_until,
        )
        return

    if data == "premium:features":
        if _blocks_feature_purchase(db, user_id):
            await query.answer(t("premium_plans_blocked", lang), show_alert=True)
            return
        await query.answer()
        st = prem.get_status(db, user_id)
        context.user_data["premium_feat_sel"] = []
        owned = set() if _demo_force_free(user_id) else set(_owned_features(st))
        await query.edit_message_text(
            _premium_feat_pick_text(lang, user_id),
            reply_markup=premium_features_keyboard(
                lang, set(), user_id=user_id, owned=owned
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    action = data.split(":", 1)[1] if ":" in data else ""

    if action in (
        "month",
        "month_once",
        "month_sub",
        "year",
        "life",
        "pay",
        "trial",
        "trial_confirm",
    ):
        if _blocks_plan_purchase(db, user_id):
            st_block = prem.get_status(db, user_id)
            # À la carte (or grace+features): show why + when pay opens. Full
            # plan / trial keep the short alert.
            if action in ("month", "year", "life", "pay") and (
                st_block.has_active_features
                and (not st_block.has_full_plan or st_block.in_stars_grace)
            ):
                detail = _plan_pay_blocked_by_features_text(lang, st_block)
                if detail:
                    await query.answer()
                    await query.edit_message_text(
                        detail,
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(
                            [
                                [
                                    InlineKeyboardButton(
                                        btn("premium_feat_back", lang),
                                        callback_data="premium:feat_back",
                                    )
                                ]
                            ]
                        ),
                    )
                    return
            await query.answer(t("premium_plans_blocked", lang), show_alert=True)
            return
        if _blocks_plans_until_first_alert(db, user_id):
            await query.answer(t("premium_need_first_alert", lang), show_alert=True)
            return

    if action == "trial_offer_dismiss":
        await query.answer()
        await query.edit_message_text("✓")
        return

    if action == "trial_confirm":
        ok, reason = prem.start_trial(db, user_id)
        st = prem.get_status(db, user_id)
        if ok:
            await query.answer()
            await query.edit_message_text(
                t(
                    "premium_trial_started",
                    lang,
                    until=_fmt_until(st.trial_until),
                )
            )
            return
        if reason == "active":
            await query.answer(
                t("premium_trial_active", lang, until=_fmt_until(st.trial_until)),
                show_alert=True,
            )
            return
        await query.answer(t("premium_trial_used", lang), show_alert=True)
        return

    if action == "label_toggle":
        currently = db.is_premium_label_enabled(user_id)
        if currently:
            await query.answer()
            db.set_premium_label_enabled(user_id, False)
            prem.clear_premium_label_cond_cache(user_id)
            if not (
                prem.get_status(db, user_id).has_full_plan
                or await prem.is_free_chat_member(context.bot, user_id)
            ):
                await asyncio.to_thread(
                    prem.pause_unentitled_subscriptions, db, user_id
                )
            await query.edit_message_text(
                t("premium_label_intro", lang),
                reply_markup=premium_label_keyboard(lang, enabled=False),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return
        prem.clear_premium_label_cond_cache(user_id)
        ok = await prem.premium_label_conditions_ok(
            context.bot, db, user_id, use_cache=False
        )
        if not ok:
            await query.answer(
                t("premium_label_need_conditions", lang),
                show_alert=True,
            )
            return
        await query.answer()
        db.set_premium_label_enabled(user_id, True)
        prem.clear_premium_label_cond_cache(user_id)
        await query.edit_message_text(
            t("premium_label_intro", lang),
            reply_markup=premium_label_keyboard(lang, enabled=True),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return

    await query.answer()

    if action == "trial":
        await query.edit_message_text(
            t("premium_trial_confirm", lang, days=prem.trial_days()),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            btn("premium_trial_confirm", lang),
                            callback_data="premium:trial_confirm",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            btn("premium_feat_back", lang),
                            callback_data="premium:feat_back",
                        )
                    ],
                ]
            ),
        )
        return

    if action == "get_free":
        await query.edit_message_text(
            t("premium_get_free_intro", lang),
            reply_markup=premium_get_free_keyboard(lang),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return

    if action == "label":
        enabled = db.is_premium_label_enabled(user_id)
        await query.edit_message_text(
            t("premium_label_intro", lang),
            reply_markup=premium_label_keyboard(lang, enabled=enabled),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return

    if action == "month":
        await query.edit_message_text(
            t("premium_month_renew_ask", lang),
            reply_markup=premium_month_renew_keyboard(lang),
        )
        return

    if action in ("pay", "month_once", "month_sub"):
        month_stars = prem.stars_price(user_id)
        surcharge = prem.refund_surcharge_for_plan(db, user_id)
        await _begin_pay_with_promo(
            query,
            context,
            user_id=user_id,
            lang=lang,
            title=t("premium_pay_title", lang),
            description_key="premium_pay_description",
            payload=prem.invoice_payload(user_id, "month"),
            stars=month_stars,
            kind="month",
            surcharge_stars=surcharge,
            subscription_period=(
                None if action == "month_once" else prem.stars_period()
            ),
        )
        return

    if action == "year":
        year_stars = prem.stars_year_price(user_id)
        surcharge = prem.refund_surcharge_for_plan(db, user_id)
        await _begin_pay_with_promo(
            query,
            context,
            user_id=user_id,
            lang=lang,
            title=t("premium_pay_year_title", lang),
            description_key="premium_pay_year_description",
            payload=prem.invoice_payload(user_id, "year"),
            stars=year_stars,
            kind="year",
            surcharge_stars=surcharge,
            subscription_period=None,
        )
        return

    if action == "life":
        life_stars = prem.stars_lifetime_price(user_id)
        surcharge = prem.refund_surcharge_for_plan(db, user_id)
        await _begin_pay_with_promo(
            query,
            context,
            user_id=user_id,
            lang=lang,
            title=t("premium_pay_life_title", lang),
            description_key="premium_pay_life_description",
            payload=prem.invoice_payload(user_id, "life"),
            stars=life_stars,
            kind="life",
            surcharge_stars=surcharge,
            subscription_period=None,
        )
        return

    if action == "promo_skip":
        if not context.user_data.get(_PENDING_PAY):
            await query.answer(t("premium_pay_failed", lang), show_alert=True)
            return
        await query.answer()
        await _finish_pending_pay(query, context, user_id=user_id, lang=lang)
        return

    if action == "promo_enter":
        if not context.user_data.get(_PENDING_PAY):
            await query.answer(t("premium_pay_failed", lang), show_alert=True)
            return
        await query.answer()
        context.user_data[_AWAITING_PROMO] = True
        await query.edit_message_text(t("premium_promo_ask", lang))
        return

    if action == "promo_cancel":
        await query.answer()
        context.user_data.pop(_PENDING_PAY, None)
        context.user_data.pop(_AWAITING_PROMO, None)
        await send_premium_screen(
            context.bot, user_id, lang, db, edit_message=query.message
        )
        return

    if action == "cancel":
        st = prem.get_status(db, user_id)
        if (
            not st.stars_charge_id
            or not st.stars_active
            or prem.is_lucky_charge(st.stars_charge_id)
        ):
            await query.edit_message_text(t("premium_cancel_none", lang))
            return
        await query.edit_message_text(
            t("premium_cancel_reason_ask", lang),
            reply_markup=premium_cancel_reason_keyboard(
                lang, kind="stars", target=""
            ),
        )
        return

    if action == "marfapr":
        channel = prem.twitch_channel_login()
        refresh = _usable_twitch_refresh(db, user_id)
        if refresh:
            from i18n import dm_main_menu_button

            await query.edit_message_text(
                t("premium_marfapr_check_prompt", lang, channel=channel),
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                btn("premium_marfapr_check", lang),
                                callback_data="premium:marfapr_check",
                            )
                        ],
                        [dm_main_menu_button(lang)],
                    ]
                ),
                disable_web_page_preview=True,
            )
            return
        redirect = twitch_oauth_redirect_uri()
        if not redirect:
            await query.edit_message_text(t("import_failed", lang))
            return
        state = create_pending_login_state(user_id, lang, purpose="premium")
        url = twitch.build_authorize_url(
            redirect_uri=redirect,
            state=state,
            force_verify=True,
        )
        from i18n import dm_main_menu_button

        await query.edit_message_text(
            with_oauth_legal(t("premium_marfapr_oauth", lang, channel=channel), lang),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            btn("premium_marfapr_auth", lang), url=url
                        )
                    ],
                    [dm_main_menu_button(lang)],
                ]
            ),
        )
        return

    if action == "marfapr_check":
        await query.answer()
        result = await _verify_marfapr_premium(context.application, user_id)
        await _reply_marfapr_verify_result(query, context, user_id, lang, result)
        return

    if action == "marfapr_sub":
        await query.answer()
        result = await _verify_marfapr_premium(context.application, user_id)
        if result in ("ok", "ok_exists", "grace", "grace_new"):
            await _reply_marfapr_verify_result(query, context, user_id, lang, result)
            return
        channel = prem.twitch_channel_login()
        await query.edit_message_text(
            t("premium_marfapr_need_sub", lang, channel=channel),
            reply_markup=_marfapr_need_sub_markup(lang, channel),
            disable_web_page_preview=True,
        )
        return

    if action == "channel":
        stars = prem.stars_channel_price(user_id)
        await query.edit_message_text(
            t("premium_channel_intro", lang, stars=stars),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            btn("premium_channel_confirm", lang),
                            callback_data="premium:channel_confirm",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            btn("premium_feat_back", lang),
                            callback_data="premium:feat_back",
                        )
                    ],
                ]
            ),
        )
        return

    if action == "channel_confirm":
        redirect = twitch_oauth_redirect_uri()
        if not redirect:
            await query.edit_message_text(t("import_failed", lang))
            return
        state = create_pending_login_state(user_id, lang, purpose="premium_channel")
        url = twitch.build_authorize_url(
            redirect_uri=redirect,
            state=state,
            scopes="",
        )
        await query.edit_message_text(
            with_oauth_legal(t("premium_channel_oauth", lang), lang),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            t("premium_channel_oauth_button", lang), url=url
                        )
                    ]
                ]
            ),
        )
        return

    if action == "channel_pay":
        pending = context.application.bot_data.get("pending_premium_channel") or {}
        info = pending.get(user_id)
        if not info:
            await query.edit_message_text(t("premium_channel_failed", lang))
            return
        login = str(info.get("twitch_login") or "")
        tid = str(info.get("twitch_user_id") or "")
        if not login or not tid:
            await query.edit_message_text(t("premium_channel_failed", lang))
            return
        existing = db.get_premium_channel(tid)
        if (existing is not None and existing.is_active()) or login == prem.twitch_channel_login():
            await query.edit_message_text(t("premium_channel_already", lang))
            return
        stars = prem.stars_channel_price(user_id)
        surcharge = prem.refund_surcharge_for_channel(db, user_id)
        await _begin_pay_with_promo(
            query,
            context,
            user_id=user_id,
            lang=lang,
            title=t("premium_channel_pay_title", lang),
            description_key="premium_channel_pay_description",
            description_kwargs={"channel": login},
            payload=prem.invoice_payload(
                user_id,
                "channel",
                twitch_user_id=tid,
                twitch_login=login,
            ),
            stars=stars,
            kind="channel",
            surcharge_stars=surcharge,
            subscription_period=prem.stars_period(),
        )
        return


async def complete_premium_channel_oauth(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    menu = main_menu(
        lang,
        is_admin=False,
        demo_active=demo_mode.is_active(owner_id),
    )
    if error or not token_info:
        await application.bot.send_message(
            owner_id, t("premium_channel_failed", lang), reply_markup=menu
        )
        return
    login = str(token_info.get("twitch_login") or "").strip().lower()
    tid = str(token_info.get("twitch_user_id") or "").strip()
    display = str(
        token_info.get("twitch_display_name") or login
    ).strip() or login
    if not login or not tid:
        await application.bot.send_message(
            owner_id, t("premium_channel_failed", lang), reply_markup=menu
        )
        return
    existing = db.get_premium_channel(tid)
    if (existing is not None and existing.is_active()) or (
        login == prem.twitch_channel_login()
    ):
        await application.bot.send_message(
            owner_id, t("premium_channel_already", lang), reply_markup=menu
        )
        return
    pending = application.bot_data.setdefault("pending_premium_channel", {})
    pending[owner_id] = {
        "twitch_user_id": tid,
        "twitch_login": login,
        "display_name": display,
    }
    stars = prem.stars_channel_price(owner_id)
    channel_label = display if display.lower() != login else login
    await application.bot.send_message(
        owner_id,
        t("premium_channel_confirm_pay", lang, channel=channel_label),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t("btn_premium_channel_pay", lang, stars=stars),
                        callback_data="premium:channel_pay",
                    )
                ]
            ]
        ),
    )


def _usable_twitch_refresh(db: Database, user_id: int) -> str | None:
    refresh = db.get_premium_twitch_refresh(user_id)
    if refresh:
        return refresh
    sync = db.get_twitch_sync(user_id)
    if sync and (sync.refresh_token or "").strip():
        return sync.refresh_token
    mon = db.get_follow_monitor(user_id)
    if mon and (mon.refresh_token or "").strip():
        return mon.refresh_token
    chat = db.get_chat_auth(user_id)
    if chat and (chat.refresh_token or "").strip():
        return chat.refresh_token
    return None


def _marfapr_subscribe_url(channel: str) -> str:
    return f"https://www.twitch.tv/subs/{channel}"


def _marfapr_need_sub_markup(lang: str, channel: str) -> InlineKeyboardMarkup:
    from i18n import dm_main_menu_button

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("btn_premium_marfapr_open", lang, channel=channel),
                    url=_marfapr_subscribe_url(channel),
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_marfapr_check", lang),
                    callback_data="premium:marfapr_check",
                )
            ],
            [dm_main_menu_button(lang)],
        ]
    )


async def _ensure_marfapr_alert(
    db: Database,
    twitch,
    owner_id: int,
    lang: str,
) -> str:
    """Activate Premium alert for the promo channel. Returns ok | ok_exists."""
    user = await prem.resolve_marfapr_user(twitch)
    if not user:
        return "ok"
    existing = next(
        (
            s
            for s in db.get_subscriptions_by_owner(owner_id)
            if s.twitch_user_id == str(user["id"])
            and s.is_demo is demo_mode.is_active(owner_id)
        ),
        None,
    )
    if existing:
        if not existing.enabled:
            db.toggle_subscription(existing.id, owner_id)
        return "ok_exists"
    db.add_subscription(
        owner_id,
        user["login"],
        str(user["id"]),
        t("import_default_template", lang),
        "dm",
        owner_id,
        None,
        disable_link_preview=True,
        enabled=True,
        notify_on_live=True,
        notify_on_end=False,
        is_demo=demo_mode.is_active(owner_id),
    )
    return "ok"


async def _verify_marfapr_premium(application: Application, owner_id: int) -> str:
    """Check Helix sub to promo channel; unlock Premium when active.

    Returns: ok | ok_exists | need_sub | auth_needed | error
    """
    from twitch import TwitchClient

    db: Database = application.bot_data["db"]
    twitch: TwitchClient = application.bot_data["twitch"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    refresh = _usable_twitch_refresh(db, owner_id)
    if not refresh:
        return "auth_needed"
    try:
        token_data = await asyncio.to_thread(twitch.refresh_user_token, refresh)
        access = token_data.get("access_token") or ""
        new_refresh = token_data.get("refresh_token") or refresh
        me = await asyncio.to_thread(twitch.get_token_user, access)
        if not me or not access:
            return "error"
        twitch_user_id = str(me.get("id") or "")
        broadcaster = await prem.resolve_marfapr_user(twitch)
        if not broadcaster:
            return "error"
        active = await asyncio.to_thread(
            twitch.check_user_subscription,
            access,
            broadcaster_id=str(broadcaster["id"]),
            user_id=twitch_user_id,
        )
    except Exception as exc:
        from premium import _twitch_refresh_requires_reauth

        if _twitch_refresh_requires_reauth(exc):
            db.set_premium_twitch(owner_id, active=False)
            db.set_premium_twitch_needs_reauth(owner_id, True)
            return "auth_needed"
        logger.warning(
            "marfapr premium verify transient for %s: %s", owner_id, exc
        )
        return "error"
    db.set_premium_twitch_refresh(owner_id, new_refresh)
    db.set_premium_twitch_needs_reauth(owner_id, False)
    if not active:
        status = db.get_premium_status(owner_id)
        was_entitled = bool(status.twitch_active) or bool(
            db.get_premium_twitch_grace_until(owner_id)
        )
        if was_entitled:
            newly = prem.enter_twitch_premium_grace(db, owner_id)
            return "grace_new" if newly else "grace"
        db.set_premium_twitch(
            owner_id,
            active=False,
            twitch_user_id=twitch_user_id,
            refresh_token=new_refresh,
        )
        prem.clear_twitch_premium_grace(db, owner_id)
        return "need_sub"
    db.set_premium_twitch(
        owner_id,
        active=True,
        twitch_user_id=twitch_user_id,
        refresh_token=new_refresh,
    )
    prem.clear_twitch_premium_grace(db, owner_id)
    return await _ensure_marfapr_alert(db, twitch, owner_id, lang)


async def _reply_marfapr_verify_result(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    lang: str,
    result: str,
) -> None:
    channel = prem.twitch_channel_login()
    if result == "ok":
        await query.edit_message_text(
            t("premium_marfapr_ok", lang, channel=channel)
        )
        return
    if result == "ok_exists":
        await query.edit_message_text(
            t("premium_marfapr_ok_exists", lang, channel=channel)
        )
        return
    if result in ("grace", "grace_new"):
        await query.edit_message_text(
            t("premium_marfapr_grace_warn", lang, channel=channel),
            reply_markup=_twitch_grace_warning_markup(lang),
            disable_web_page_preview=True,
        )
        return
    if result == "need_sub":
        await query.edit_message_text(
            t("premium_marfapr_need_sub", lang, channel=channel),
            reply_markup=_marfapr_need_sub_markup(lang, channel),
            disable_web_page_preview=True,
        )
        return
    if result == "auth_needed":
        redirect = twitch_oauth_redirect_uri()
        if not redirect:
            await query.edit_message_text(t("import_failed", lang))
            return
        twitch = context.application.bot_data["twitch"]
        state = create_pending_login_state(user_id, lang, purpose="premium")
        url = twitch.build_authorize_url(
            redirect_uri=redirect,
            state=state,
            force_verify=True,
        )
        await query.edit_message_text(
            with_oauth_legal(t("premium_marfapr_oauth", lang, channel=channel), lang),
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(btn("premium_marfapr_auth", lang), url=url)]]
            ),
        )
        return
    await query.edit_message_text(t("import_failed", lang))


async def complete_premium_oauth(
    application: Application,
    owner_id: int,
    error: str | None,
    token_info: dict[str, str] | None,
) -> None:
    db: Database = application.bot_data["db"]
    lang = db.get_user_locale(owner_id) or DEFAULT_LOCALE
    channel = prem.twitch_channel_login()
    menu = main_menu(
        lang,
        is_admin=False,
        demo_active=demo_mode.is_active(owner_id),
    )
    if error:
        await application.bot.send_message(
            owner_id, t("import_failed", lang), reply_markup=menu
        )
        return
    info = token_info or {}
    from oauth_tokens import apply_oauth_success_tokens, restore_after_twitch_oauth

    apply_oauth_success_tokens(db, owner_id, info)
    await restore_after_twitch_oauth(application, owner_id)
    # OAuth only binds Twitch; subscription check is a separate button.
    db.set_premium_twitch(
        owner_id,
        active=False,
        twitch_user_id=info.get("twitch_user_id") or "",
        refresh_token=info.get("refresh_token") or None,
    )
    db.set_premium_twitch_needs_reauth(owner_id, False)
    from i18n import dm_main_menu_button

    await application.bot.send_message(
        owner_id,
        t("premium_marfapr_after_auth", lang, channel=channel),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        btn("premium_marfapr", lang),
                        callback_data="premium:marfapr_sub",
                    )
                ],
                [dm_main_menu_button(lang)],
            ]
        ),
        disable_web_page_preview=True,
    )


async def precheckout_premium(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from config import show_premium_ui

    query = update.pre_checkout_query
    if not show_premium_ui():
        await query.answer(ok=False, error_message="Premium disabled")
        return
    if prem.parse_invoice_payload(query.invoice_payload) is None:
        await query.answer(ok=False, error_message="Unknown invoice")
        return
    await query.answer(ok=True)


async def successful_premium_payment(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from bot import _user_lang
    from config import show_premium_ui

    if not show_premium_ui():
        return
    msg = update.message
    if not msg or not msg.successful_payment:
        return
    payment = msg.successful_payment
    parsed = prem.parse_invoice_payload(payment.invoice_payload)
    if parsed is None:
        charge_id = payment.telegram_payment_charge_id or ""
        payload = (payment.invoice_payload or "")[:200]
        logger.error(
            "Premium payment with unknown invoice_payload charge_id=%s payload=%r",
            charge_id,
            payload,
        )
        analytics.capture(
            update.effective_user.id if update.effective_user else None,
            "premium_payment_unknown_payload",
            {
                "charge_id": charge_id,
                "payload_prefix": payload,
                "stars": int(payment.total_amount or 0),
            },
        )
        analytics.capture_exception(
            RuntimeError("premium payment unknown invoice_payload"),
            user_id=update.effective_user.id if update.effective_user else None,
            properties={
                "charge_id": charge_id,
                "payload_prefix": payload,
                "ops": "successful_premium_payment",
            },
        )
        return
    lang = _user_lang(context, update.effective_user.id)
    db: Database = context.application.bot_data["db"]
    charge_id = payment.telegram_payment_charge_id
    stars_paid = int(payment.total_amount or 0)
    now = int(time.time())
    # PTB 21.8+: subscription_expiration_date is datetime, not unix int
    exp = payment.subscription_expiration_date
    until_sub = int(exp.timestamp()) if exp is not None else 0
    attr = _attribution_for_payment(context, parsed.user_id, parsed)
    until_unix = 0
    features_s = ""
    stars_eff = stars_paid
    is_renewal = prem.is_purchase_renewal(db, parsed)

    if parsed.kind in prem.GIFT_INVOICE_KINDS:
        plan = prem.gift_plan_kind(parsed.kind) or "month"
        if plan == "year":
            stars_eff = stars_paid or prem.stars_year_price(parsed.user_id)
        elif plan == "life":
            stars_eff = stars_paid or prem.stars_lifetime_price(parsed.user_id)
        else:
            stars_eff = stars_paid or prem.stars_price(parsed.user_id)
        gift = db.create_premium_gift(
            buyer_id=parsed.user_id,
            kind=plan,
            charge_id=charge_id,
            stars=stars_eff,
        )
        prem.apply_gift_purchase_commission(
            db,
            buyer_id=parsed.user_id,
            charge_id=charge_id,
            kind=plan,
            stars_paid=stars_eff,
        )
        db.record_premium_purchase(
            user_id=parsed.user_id,
            charge_id=charge_id,
            kind=parsed.kind,
            stars=stars_eff,
            features="",
            until_unix=0,
            source=attr.get("source", ""),
            source_feature=attr.get("feature", ""),
            is_renewal=is_renewal,
        )
        if parsed.promo_code:
            db.redeem_premium_promo(
                parsed.promo_code, parsed.user_id, charge_id=charge_id
            )
        prem.clear_all_refund_surcharge(db, parsed.user_id)
        analytics.capture(
            parsed.user_id,
            "premium_gift_purchased",
            {
                "kind": plan,
                "stars": stars_eff,
                "promo_code": parsed.promo_code or "",
                **attr,
            },
        )
        await msg.reply_text(
            t("premium_gift_pay_done", lang, user_id=parsed.user_id),
            parse_mode=ParseMode.HTML,
        )
        from handlers.premium_gift import start_gift_customize

        await start_gift_customize(update, context, token=gift.token)
        return

    if parsed.kind in ("month", "legacy"):
        until_unix = until_sub if until_sub > 0 else now + prem.stars_period()
        stars_eff = stars_paid or prem.stars_price(parsed.user_id)
        prem.apply_stars_payment(
            db,
            parsed.user_id,
            charge_id=charge_id,
            until_unix=until_unix,
            stars_paid=stars_eff,
        )
        # Promo month is one-shot (no subscription_period) — same as year.
        if parsed.promo_code:
            db.set_premium_stars_canceled(parsed.user_id, True)
        prem.clear_all_refund_surcharge(db, parsed.user_id)
    elif parsed.kind == "year":
        until_unix = prem.stars_year_extend_until(db, parsed.user_id, now=now)
        stars_eff = stars_paid or prem.stars_year_price(parsed.user_id)
        prem.apply_stars_payment(
            db,
            parsed.user_id,
            charge_id=charge_id,
            until_unix=until_unix,
            stars_paid=stars_eff,
        )
        # One-shot year: no Telegram auto-renew to cancel.
        db.set_premium_stars_canceled(parsed.user_id, True)
        prem.clear_all_refund_surcharge(db, parsed.user_id)
    elif parsed.kind == "life":
        until_unix = 0
        stars_eff = stars_paid or prem.stars_lifetime_price(parsed.user_id)
        prem.apply_lifetime_payment(
            db,
            parsed.user_id,
            charge_id=charge_id,
            stars_paid=stars_eff,
        )
        prem.clear_all_refund_surcharge(db, parsed.user_id)
    elif parsed.kind == "feat":
        # Telegram subscription → until_sub. One-shot (promo / mid-cycle
        # proration) → align to existing feature billing date when present.
        if until_sub > 0:
            until_unix = until_sub
        else:
            anchor = prem.feature_billing_anchor_until(
                prem.get_status(db, parsed.user_id), now=now
            )
            until_unix = anchor if anchor > now else now + prem.stars_period()
        features_s = ",".join(parsed.features)
        stars_eff = stars_paid or (
            prem.stars_feature_price(parsed.user_id) * max(1, len(parsed.features))
        )
        prem.apply_features_payment(
            db,
            parsed.user_id,
            feature_ids=parsed.features,
            charge_id=charge_id,
            until_unix=until_unix,
            stars_paid=stars_eff,
        )
        # No subscription_expiration_date ⇒ one-shot (promo or cycle align).
        if until_sub <= 0:
            for fid in parsed.features:
                db.set_premium_feature_canceled(parsed.user_id, fid)
        prem.clear_refund_surcharge_keys(db, parsed.user_id, list(parsed.features))
    elif parsed.kind == "channel":
        pending = context.application.bot_data.get("pending_premium_channel") or {}
        info = pending.pop(parsed.user_id, None) or {}
        existing = db.get_premium_channel(parsed.twitch_user_id)
        display = str(
            info.get("display_name")
            or (existing.display_name if existing else "")
            or parsed.twitch_login
        )
        until_unix = until_sub if until_sub > 0 else now + prem.stars_period()
        features_s = str(parsed.twitch_login or "")
        stars_eff = stars_paid or prem.stars_channel_price(parsed.user_id)
        prem.apply_premium_channel_payment(
            db,
            parsed.user_id,
            twitch_user_id=parsed.twitch_user_id,
            twitch_login=parsed.twitch_login,
            display_name=display,
            charge_id=charge_id,
            until_unix=until_unix,
            stars_paid=stars_eff,
        )
        if parsed.promo_code:
            db.set_premium_channel_canceled(parsed.twitch_user_id, True)
        db.record_premium_purchase(
            user_id=parsed.user_id,
            charge_id=charge_id,
            kind="channel",
            stars=stars_eff,
            features=features_s,
            until_unix=until_unix,
            source=attr.get("source", ""),
            source_feature=attr.get("feature", ""),
            is_renewal=is_renewal,
        )
        prem.clear_refund_surcharge_keys(
            db, parsed.user_id, [prem.SURCHARGE_CHANNEL_KEY]
        )
        if parsed.promo_code:
            db.redeem_premium_promo(
                parsed.promo_code, parsed.user_id, charge_id=charge_id
            )
        analytics.capture(
            parsed.user_id,
            "premium_channel_purchased",
            {
                "stars": stars_eff,
                "twitch_login": parsed.twitch_login,
                "twitch_user_id": parsed.twitch_user_id,
                "is_renewal": is_renewal,
                "promo_code": parsed.promo_code or "",
                **attr,
            },
        )
        if not is_renewal:
            await msg.reply_text(
                t(
                    "premium_channel_pay_done",
                    lang,
                    channel=display or parsed.twitch_login,
                    user_id=parsed.user_id,
                    until=_fmt_until(until_unix),
                ),
                parse_mode=ParseMode.HTML,
            )
        return

    if parsed.promo_code:
        db.redeem_premium_promo(
            parsed.promo_code, parsed.user_id, charge_id=charge_id
        )

    kind = parsed.kind if parsed.kind != "legacy" else "month"
    db.record_premium_purchase(
        user_id=parsed.user_id,
        charge_id=charge_id,
        kind=kind,
        stars=stars_eff,
        features=features_s,
        until_unix=until_unix,
        source=attr.get("source", ""),
        source_feature=attr.get("feature", ""),
        is_renewal=is_renewal,
    )
    analytics.capture(
        parsed.user_id,
        "premium_purchased",
        {
            "kind": parsed.kind,
            "stars": stars_eff,
            "features": list(parsed.features) if parsed.kind == "feat" else [],
            "promo_code": parsed.promo_code or "",
            **attr,
        },
    )
    await msg.reply_text(
        t("premium_pay_done", lang, user_id=parsed.user_id),
        parse_mode=ParseMode.HTML,
    )


async def refunded_premium_payment(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Telegram notified a Stars refund — drop that charge's Premium entitlements."""
    msg = update.message
    if not msg or not msg.refunded_payment:
        return
    rp = msg.refunded_payment
    charge_id = str(rp.telegram_payment_charge_id or "").strip()
    if not charge_id:
        return
    db: Database = context.application.bot_data["db"]
    from_user = update.effective_user.id if update.effective_user else 0
    owner_id = db.find_user_id_by_premium_charge(charge_id) or int(from_user or 0)
    if owner_id <= 0:
        logger.warning(
            "refunded_payment unknown charge=%s from_user=%s",
            charge_id[:24],
            from_user,
        )
        analytics.capture(
            from_user or None,
            "premium_refund_unknown_charge",
            {"charge_id": charge_id, "stars": int(rp.total_amount or 0)},
        )
        return
    try:
        await context.bot.edit_user_star_subscription(
            user_id=int(owner_id),
            telegram_payment_charge_id=charge_id,
            is_canceled=True,
        )
    except Exception:
        logger.info(
            "edit_user_star_subscription after refunded_payment skipped user=%s",
            owner_id,
            exc_info=True,
        )
    revoked = prem.revoke_premium_for_charge(db, int(owner_id), charge_id)
    # User-initiated refunds mark premium_purchases.user_refund — skip surcharge.
    surcharge = prem.record_refund_surcharge_for_charge(
        db,
        int(owner_id),
        charge_id,
        refund_unix=int(time.time()),
        stars_fallback=int(rp.total_amount or 0),
    )
    logger.info(
        "refunded_payment revoked user=%s charge=%s kinds=%s stars=%s surcharge=%s",
        owner_id,
        charge_id[:24],
        revoked,
        int(rp.total_amount or 0),
        surcharge,
    )
    analytics.capture(
        int(owner_id),
        "premium_refunded",
        {
            "charge_id": charge_id,
            "stars": int(rp.total_amount or 0),
            "revoked": revoked,
            "surcharge_stars": surcharge,
            "from_user": int(from_user or 0),
        },
    )


async def cancel_reason_wiz_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """Capture free-text churn reason after «Other». Returns True if consumed."""
    pending = context.user_data.get(_AWAITING_CANCEL_REASON)
    if not isinstance(pending, dict):
        return False
    kind = str(pending.get("kind") or "")
    target = str(pending.get("target") or "")
    if kind not in ("stars", "feat", "channel"):
        context.user_data.pop(_AWAITING_CANCEL_REASON, None)
        return False
    user_id = update.effective_user.id
    from bot import _user_lang

    lang = _user_lang(context, user_id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        context.user_data.pop(_AWAITING_CANCEL_REASON, None)
        return False
    if raw.startswith("/"):
        context.user_data.pop(_AWAITING_CANCEL_REASON, None)
        return False
    db: Database = context.application.bot_data["db"]
    context.user_data.pop(_AWAITING_CANCEL_REASON, None)
    until_txt, err = await _execute_premium_cancel(
        bot=context.bot,
        db=db,
        user_id=user_id,
        kind=kind,
        target=target,
    )
    if err:
        await update.effective_message.reply_text(t(err, lang))
        return True
    _capture_cancel_reason(
        user_id,
        reason="other",
        kind=kind,
        target=target,
        reason_text=raw,
    )
    await update.effective_message.reply_text(
        t("premium_cancel_done", lang, until=until_txt or "")
    )
    return True


async def promo_wiz_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Handle promo code text while awaiting input. Returns True if consumed."""
    if not context.user_data.get(_AWAITING_PROMO):
        return False
    if not isinstance(context.user_data.get(_PENDING_PAY), dict):
        context.user_data.pop(_AWAITING_PROMO, None)
        return False
    user_id = update.effective_user.id
    from bot import _user_lang

    lang = _user_lang(context, user_id)
    raw = (update.effective_message.text or "").strip()
    if is_menu_button(raw) or raw in all_wizard_nav_buttons():
        if raw == btn("wizard_cancel", lang) or raw in {
            btn("wizard_cancel", loc) for loc in ("ru", "en")
        }:
            context.user_data.pop(_PENDING_PAY, None)
            context.user_data.pop(_AWAITING_PROMO, None)
            db: Database = context.application.bot_data["db"]
            await send_premium_screen(context.bot, user_id, lang, db)
            return True
        return False
    db = context.application.bot_data["db"]
    pending = context.user_data.get(_PENDING_PAY) or {}
    kind = str(pending.get("kind") or "")
    promo, reason = prem.validate_promo_for_user(db, user_id, raw, kind=kind)
    if reason == "used":
        await update.effective_message.reply_text(t("premium_promo_used", lang))
        return True
    if reason == "expired":
        await update.effective_message.reply_text(t("premium_promo_expired", lang))
        return True
    if reason == "kind_blocked":
        await update.effective_message.reply_text(t("premium_promo_kind_blocked", lang))
        return True
    if promo is None or reason != "ok":
        await update.effective_message.reply_text(t("premium_promo_invalid", lang))
        return True
    # Fake query-like object for edit_message_text on a new reply path.
    class _PayMsg:
        def __init__(self, bot, chat_id: int):
            self._bot = bot
            self._chat_id = chat_id

        def get_bot(self):
            return self._bot

        async def edit_message_text(self, text, reply_markup=None, **_kwargs):
            await self._bot.send_message(
                self._chat_id, text, reply_markup=reply_markup
            )

    query = _PayMsg(context.bot, update.effective_chat.id)
    await _finish_pending_pay(
        query,
        context,
        user_id=user_id,
        lang=lang,
        promo_code=promo.code,
        promo_percent=int(promo.discount_percent),
    )
    return True


def _twitch_grace_warning_markup(lang: str) -> InlineKeyboardMarkup:
    from i18n import dm_main_menu_button

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_marfapr_restore", lang),
                    callback_data="premium:marfapr",
                )
            ],
            [dm_main_menu_button(lang)],
        ]
    )


def _stars_pay_restore_markup(lang: str) -> InlineKeyboardMarkup:
    """Grace-only: open Premium screen to pick a plan again."""
    from i18n import dm_main_menu_button

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_stars_restore", lang),
                    callback_data="premium:restore_pay",
                )
            ],
            [dm_main_menu_button(lang)],
        ]
    )


def _dm_menu_only_markup(lang: str) -> InlineKeyboardMarkup:
    from i18n import dm_main_menu_keyboard

    return dm_main_menu_keyboard(lang)


def _pay_remind_url_markup(lang: str, *, label: str, url: str) -> InlineKeyboardMarkup:
    from i18n import dm_main_menu_button, premium_invoice_link_keyboard

    rows = list(premium_invoice_link_keyboard(lang, pay_label=label, pay_url=url).inline_keyboard)
    rows.append([dm_main_menu_button(lang)])
    return InlineKeyboardMarkup(rows)


def _feat_remind_features_text(lang: str, feature_ids: tuple[str, ...] | list[str]) -> str:
    lines: list[str] = []
    for fid in feature_ids:
        name = t(
            prem.feature_label_key(fid),
            lang,
            free_limit=prem.free_active_limit(),
        )
        lines.append(f"• {name}")
    return "\n".join(lines)


async def _create_stars_invoice_link(
    bot,
    *,
    title: str,
    description: str,
    payload: str,
    stars: int,
    subscription_period: int | None = None,
) -> str | None:
    prices = [LabeledPrice(title, max(1, int(stars)))]
    kwargs: dict = {
        "title": title,
        "description": description,
        "payload": payload,
        "provider_token": "",
        "currency": "XTR",
        "prices": prices,
    }
    if subscription_period is not None:
        kwargs["subscription_period"] = int(subscription_period)
    try:
        return await bot.create_invoice_link(**kwargs)
    except Exception:
        logger.exception("create_invoice_link failed payload=%s", payload)
        return None


async def _year_extend_invoice(
    bot,
    db: Database,
    user_id: int,
    lang: str,
    *,
    source: str,
) -> tuple[str, int, int] | None:
    """Create one-shot year invoice. Returns (link, list_stars, total) or None."""
    stars = prem.stars_year_price(user_id)
    surcharge = prem.refund_surcharge_for_plan(db, user_id)
    total = max(1, stars + max(0, surcharge))
    payload = prem.attach_invoice_attribution(
        prem.invoice_payload(user_id, "year"),
        source,
        "",
    )
    desc = t("premium_pay_year_description", lang, stars=stars)
    if surcharge > 0:
        desc = f"{desc}\n{t('premium_pay_surcharge_note', lang, stars=surcharge)}"
    link = await _create_stars_invoice_link(
        bot,
        title=t("premium_pay_year_title", lang),
        description=desc,
        payload=payload,
        stars=total,
        subscription_period=None,
    )
    if not link:
        return None
    return link, stars, total


async def send_stars_grace_dm(bot, db: Database, user_id: int, lang: str) -> str:
    """Grace DM: Restore for month/legacy; «Продлить» + year invoice for yearly.

    Returns the delivery outcome for this user ("sent" / "blocked" / "failed").
    """
    alerts = _period_alert_count(db, user_id)
    if prem.stars_plan_kind(db, user_id) == "year":
        created = await _year_extend_invoice(
            bot, db, user_id, lang, source="stars_grace"
        )
        if created:
            link, _stars, total = created
            return await _send_dm_html(
                bot,
                db,
                user_id,
                t("premium_stars_grace_warn_year", lang, alerts=alerts),
                reply_markup=_pay_remind_url_markup(
                    lang,
                    label=t("btn_premium_stars_extend_year", lang, stars=total),
                    url=link,
                ),
                disable_web_page_preview=True,
                outbound_kind="stars_premium_grace",
            )
    return await _send_dm_html(
        bot,
        db,
        user_id,
        t("premium_stars_grace_warn", lang, alerts=alerts),
        reply_markup=_stars_pay_restore_markup(lang),
        disable_web_page_preview=True,
        outbound_kind="stars_premium_grace",
    )


async def send_pay_reminder_dm(
    bot,
    db: Database,
    reminder: prem.PayReminder,
    lang: str,
) -> str:
    """DM pay reminder; attach full-price renew invoice for canceled feat/channel.

    Returns the delivery outcome for this user ("sent" / "blocked" / "failed").
    """
    until = _fmt_until(reminder.until_unix)
    if reminder.kind == "stars":
        # Restore is grace-only. Yearly reminder gets «Продлить» + year invoice.
        if reminder.stars_plan_kind == "year":
            created = await _year_extend_invoice(
                bot, db, reminder.user_id, lang, source="pay_remind"
            )
            if created:
                link, stars, total = created
                alerts = _period_alert_count(db, reminder.user_id)
                return await _send_dm_html(
                    bot,
                    db,
                    reminder.user_id,
                    t(
                        "premium_stars_pay_remind_year",
                        lang,
                        until=until,
                        stars=stars,
                        alerts=alerts,
                    ),
                    reply_markup=_pay_remind_url_markup(
                        lang,
                        label=t("btn_premium_stars_extend_year", lang, stars=total),
                        url=link,
                    ),
                    disable_web_page_preview=True,
                    outbound_kind="stars_pay_remind",
                )
        alerts = _period_alert_count(db, reminder.user_id)
        return await _send_dm_html(
            bot,
            db,
            reminder.user_id,
            t("premium_stars_pay_remind", lang, until=until, alerts=alerts),
            reply_markup=_dm_menu_only_markup(lang),
            disable_web_page_preview=True,
            outbound_kind="stars_pay_remind",
        )

    if reminder.kind == "feat":
        features_txt = _feat_remind_features_text(lang, reminder.feature_ids)
        invoice_ids = [
            fid
            for fid in reminder.invoice_feature_ids
            if fid in prem.purchasable_feature_ids()
        ]
        if invoice_ids:
            monthly = prem.stars_feature_price(reminder.user_id) * len(invoice_ids)
            surcharge = prem.refund_surcharge_for_features(
                db, reminder.user_id, invoice_ids
            )
            total = max(1, monthly + max(0, surcharge))
            payload = prem.attach_invoice_attribution(
                prem.invoice_payload(reminder.user_id, "feat", invoice_ids),
                "pay_remind",
                "",
            )
            desc = t("premium_pay_feat_description", lang, stars=monthly)
            if surcharge > 0:
                desc = f"{desc}\n{t('premium_pay_surcharge_note', lang, stars=surcharge)}"
            link = await _create_stars_invoice_link(
                bot,
                title=t("premium_pay_feat_title", lang),
                description=desc,
                payload=payload,
                stars=total,
                subscription_period=prem.stars_period(),
            )
            if link:
                return await _send_dm_html(
                    bot,
                    db,
                    reminder.user_id,
                    t(
                        "premium_feat_pay_remind_invoice",
                        lang,
                        until=until,
                        features=features_txt,
                        stars=monthly,
                        alerts=_period_alert_count(db, reminder.user_id),
                    ),
                    reply_markup=_pay_remind_url_markup(
                        lang,
                        label=t("btn_premium_feat_pay", lang, stars=total),
                        url=link,
                    ),
                    disable_web_page_preview=True,
                    outbound_kind="feat_pay_remind",
                )
        return await _send_dm_html(
            bot,
            db,
            reminder.user_id,
            t(
                "premium_feat_pay_remind",
                lang,
                until=until,
                features=features_txt,
                alerts=_period_alert_count(db, reminder.user_id),
            ),
            reply_markup=_dm_menu_only_markup(lang),
            disable_web_page_preview=True,
            outbound_kind="feat_pay_remind",
        )

    if reminder.kind == "channel":
        channel = reminder.channel_login or reminder.channel_twitch_user_id
        if reminder.channel_canceled and reminder.channel_twitch_user_id:
            monthly = prem.stars_channel_price(reminder.user_id)
            surcharge = prem.refund_surcharge_for_channel(db, reminder.user_id)
            total = max(1, monthly + max(0, surcharge))
            payload = prem.attach_invoice_attribution(
                prem.invoice_payload(
                    reminder.user_id,
                    "channel",
                    twitch_user_id=reminder.channel_twitch_user_id,
                    twitch_login=reminder.channel_login,
                ),
                "pay_remind",
                "",
            )
            desc = t(
                "premium_channel_pay_description",
                lang,
                stars=monthly,
                channel=channel,
            )
            if surcharge > 0:
                desc = f"{desc}\n{t('premium_pay_surcharge_note', lang, stars=surcharge)}"
            link = await _create_stars_invoice_link(
                bot,
                title=t("premium_channel_pay_title", lang),
                description=desc,
                payload=payload,
                stars=total,
                subscription_period=prem.stars_period(),
            )
            if link:
                return await _send_dm_html(
                    bot,
                    db,
                    reminder.user_id,
                    t(
                        "premium_channel_pay_remind_invoice",
                        lang,
                        until=until,
                        channel=channel,
                        stars=monthly,
                    ),
                    reply_markup=_pay_remind_url_markup(
                        lang,
                        label=btn("premium_pay", lang),
                        url=link,
                    ),
                    disable_web_page_preview=True,
                    outbound_kind="channel_pay_remind",
                )
        return await _send_dm_html(
            bot,
            db,
            reminder.user_id,
            t(
                "premium_channel_pay_remind",
                lang,
                until=until,
                channel=channel,
            ),
            reply_markup=_dm_menu_only_markup(lang),
            disable_web_page_preview=True,
            outbound_kind="channel_pay_remind",
        )


async def refresh_premium_twitch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    from handlers.background_jobs import sync_optional_jobs
    from telegram.error import Forbidden

    db: Database = context.application.bot_data["db"]
    twitch: TwitchClient = context.application.bot_data["twitch"]
    broadcaster = await prem.resolve_marfapr_user(twitch)
    b_id = str(broadcaster["id"]) if broadcaster else None
    for uid in db.list_premium_twitch_user_ids():
        _active, newly_reauth, newly_grace = await asyncio.to_thread(
            prem.refresh_twitch_premium, db, twitch, uid, broadcaster_id=b_id
        )
        if newly_reauth:
            from oauth_tokens import request_twitch_reauth

            await request_twitch_reauth(
                context.application, uid, reason="premium_twitch"
            )
            continue
        if not newly_grace:
            continue
        if db.is_bot_blocked(uid):
            continue
        lang = db.get_user_locale(uid) or DEFAULT_LOCALE
        channel = prem.twitch_channel_login()
        try:
            await context.bot.send_message(
                uid,
                t("premium_marfapr_grace_warn", lang, channel=channel),
                reply_markup=_twitch_grace_warning_markup(lang),
                disable_web_page_preview=True,
            )
        except Forbidden:
            from handlers.delivery import apply_user_blocked

            apply_user_blocked(db, uid, source="twitch_premium_grace")
        except BadRequest:
            logger.exception("Failed to send Twitch Premium grace warn to %s", uid)
    sync_optional_jobs(context.application.job_queue, db)
