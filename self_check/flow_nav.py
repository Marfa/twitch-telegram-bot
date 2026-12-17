"""Escape-hatch helpers: Cancel / Back / main-menu Reply keyboard."""
from __future__ import annotations

import re
from typing import Any

from i18n import (
    SUPPORTED_LOCALES,
    all_wizard_nav_buttons,
    btn,
    inline_screen_callback_prefixes,
    screen_escape_labels,
    t,
)
from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup

# Inline callbacks that exit, decline, or step back in a wizard.
_INLINE_ESCAPE_CALLBACK_RE = re.compile(
    r"(?:"
    r":cancel$|"
    r":back$|"
    r"^watch_nav:(?:back|cancel)$|"
    r"^wizard_nav:(?:back|cancel)$|"
    r"^alert_type:cancel$|"
    r"^edit_type_pick_cancel:|"
    r"^premium_gate:(?:cancel|skip)$|"
    r"^premium_early:back$|"
    r"^lang:cancel$|"
    r"^admin_type:cancel$|"
    r"^admin_audience:cancel$|"
    r"^stream_sched:confirm:0$|"
    r"^stream_sched:publish:0$|"
    r"^stream_sched:vac_auto:0$|"
    r"^import_oauth:cancel$|"
    r"^alert_history:menu$|"
    r"^share_decline$|"
    r"^gift_decline$|"
    r"^welcome_del:\d+$|"
    r"^welcome_offer:no$|"
    r"^premium:gift_skip_(?:msg|img)$|"
    r"^premium:feat_back$|"
    r"^premium:refund$|"
    r"^premium:refund_no:\d+$|"
    r"^premium:promo_cancel$|"
    r"^premium:promo_skip$|"
    r"^premium:cancel_reason:.+:(?:skip|other_skip|back_ask)$|"
    r"^twitch_link:decline$|"
    r"^delete_all:no$|"
    r"^list_del_no:\d+$|"
    r"^topics:(?:intro_)?delete_no$|"
    r"^dest_topic:delete_no$|"
    r"^ignored_words:cancel$|"
    r"^ignore_igdb:cancel$|"
    r"^ignore_igdb_del:cancel$|"
    r"^ignore_keywords:(?:cancel|back)$|"
    r"^cbtn:(?:cancel|back)$|"
    r"^strip_name:(?:cancel|back)$|"
    r"^edit_f:\d+:button_style_back$|"
    r"^template_typo:0$|"
    r"^stored_typo_fix:0$|"
    r"^gv:(?:close|hub)$|"
    r"^schq:list:(?:when|day|week)$|"
    r"^dm_menu$"
    r")"
)

# Inline panels declared in the i18n screen registry (menu_other:, …) leave the
# main reply keyboard in place, so they are not traps.
_INLINE_ESCAPE_CALLBACK_PREFIXES = inline_screen_callback_prefixes()


def _decline_labels() -> set[str]:
    labels: set[str] = set()
    for loc in SUPPORTED_LOCALES:
        labels.add(t("stream_schedule_no", loc))
        labels.add(t("stream_schedule_publish_no", loc))
        labels.add(t("ignored_words_cancel", loc))
        labels.add(t("share_decline", loc))
        labels.add(t("premium_gift_decline", loc))
        labels.add(t("twitch_link_decline", loc))
        labels.add(btn("premium_feat_back", loc))
        labels.add(btn("welcome_demo_offer_no", loc))
    return labels


def escape_hatch_reply_labels() -> set[str]:
    return all_wizard_nav_buttons() | screen_escape_labels() | _decline_labels()


def reply_keyboard_labels(markup: ReplyKeyboardMarkup | None) -> set[str]:
    if markup is None:
        return set()
    labels: set[str] = set()
    for row in markup.keyboard:
        for key in row:
            labels.add(key.text)
    return labels


def inline_keyboard_buttons(
    markup: InlineKeyboardMarkup | None,
) -> list[tuple[str, str | None]]:
    if markup is None:
        return []
    out: list[tuple[str, str | None]] = []
    for row in markup.inline_keyboard:
        for key in row:
            out.append((key.text, key.callback_data))
    return out


def markup_has_escape_hatch(markup: Any) -> bool:
    """True when Reply or Inline markup exposes Cancel, Back, or menu navigation."""
    if markup is None:
        return False
    escape = escape_hatch_reply_labels()
    if isinstance(markup, ReplyKeyboardMarkup):
        return bool(reply_keyboard_labels(markup) & escape)
    if isinstance(markup, InlineKeyboardMarkup):
        for text, callback in inline_keyboard_buttons(markup):
            if text in escape:
                return True
            if callback and (
                callback.startswith(_INLINE_ESCAPE_CALLBACK_PREFIXES)
                or _INLINE_ESCAPE_CALLBACK_RE.search(callback)
            ):
                return True
        return False
    return False


def markups_from_call(kwargs: dict[str, Any]) -> list[Any]:
    markup = kwargs.get("reply_markup")
    return [markup] if markup is not None else []


def turn_has_escape_hatch(
    markups: list[Any], *, pulsed_wizard_keyboard: bool = False
) -> bool:
    if pulsed_wizard_keyboard:
        return True
    return any(markup_has_escape_hatch(m) for m in markups)
