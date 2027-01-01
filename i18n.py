from __future__ import annotations

import calendar as cal_mod
import html
import itertools
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

SUPPORTED_LOCALES = ("en", "ru", "uk", "it", "es")
DEFAULT_LOCALE = "en"
SCHEDULE_TZ = timezone(timedelta(hours=3))
# IANA name for Twitch Helix schedule API (must not be "UTC+03:00").
SCHEDULE_TZ_NAME = "Europe/Moscow"
# Default city TZ when the user has not set schedule_utc_offset_minutes.
_LOCALE_DEFAULT_TZ = {
    "ru": "Europe/Moscow",
    "en": "America/New_York",
    "uk": "Europe/Kyiv",
    "it": "Europe/Rome",
    "es": "Europe/Madrid",
}


def disabled_inline_button(
    text: str,
    *,
    style: str | None = None,
    icon_custom_emoji_id: str | None = None,
) -> InlineKeyboardButton:
    """Bot API 10.3 DisabledButton — shown, does nothing (no callback)."""
    kwargs: dict = {}
    if style is not None:
        kwargs["style"] = style
    if icon_custom_emoji_id is not None:
        kwargs["icon_custom_emoji_id"] = icon_custom_emoji_id
    return InlineKeyboardButton(text, api_kwargs={"disabled": {}}, **kwargs)


def is_disabled_inline_button(button: InlineKeyboardButton) -> bool:
    return "disabled" in button.to_dict()


def inline_markup_force_reply(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Bot API 10.3 force_reply on inline markup (opens reply UI).

    Do not combine with the persistent private reply menu — conflicts with
    reply-keyboard rules. Helper only until a safe call site is chosen.
    """
    return InlineKeyboardMarkup(
        markup.inline_keyboard,
        api_kwargs={"force_reply": True},
    )


def reply_markup_force_reply(markup: ReplyKeyboardMarkup) -> ReplyKeyboardMarkup:
    """Bot API 10.3 force_reply on a reply keyboard (opens reply UI)."""
    return ReplyKeyboardMarkup(
        markup.keyboard,
        resize_keyboard=markup.resize_keyboard,
        one_time_keyboard=markup.one_time_keyboard,
        selective=markup.selective,
        input_field_placeholder=markup.input_field_placeholder,
        is_persistent=markup.is_persistent,
        api_kwargs={"force_reply": True},
    )


def default_utc_offset_minutes_for_locale(lang: str) -> int:
    """UTC offset (minutes) for the locale's default city, including current DST."""
    from zoneinfo import ZoneInfo

    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    zone = _LOCALE_DEFAULT_TZ.get(loc, _LOCALE_DEFAULT_TZ[DEFAULT_LOCALE])
    return int(datetime.now(ZoneInfo(zone)).utcoffset().total_seconds() // 60)


def _load_strings() -> dict[str, dict[str, str]]:
    import json
    from pathlib import Path

    base = Path(__file__).resolve().parent / "locales"
    out: dict[str, dict[str, str]] = {}
    for loc in SUPPORTED_LOCALES:
        path = base / f"{loc}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid locale file: {path}")
        out[loc] = {str(k): str(v) for k, v in data.items()}
    return out


_STRINGS: dict[str, dict[str, str]] = _load_strings()


def reload_strings() -> dict[str, int]:
    """Re-read locales/*.json into memory. Raises on invalid JSON; leaves old strings intact."""
    loaded = _load_strings()
    _STRINGS.clear()
    _STRINGS.update(loaded)
    return {loc: len(strings) for loc, strings in loaded.items()}


def t(key: str, lang: str, **kwargs: object) -> str:
    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    text = _STRINGS[locale].get(key)
    if text is None:
        text = _STRINGS[DEFAULT_LOCALE].get(key)
    if text is None:
        # Unknown key (e.g. a newly added dest invite-link message): fall back
        # to the invite-link-not-supported copy instead of raising.
        text = _STRINGS[locale].get("dest_invite_link_not_supported") or _STRINGS[DEFAULT_LOCALE].get(
            "dest_invite_link_not_supported", key
        )
    return text.format(**kwargs) if kwargs else text


_IGDB_HOME_URL = "https://www.igdb.com"


def igdb_attribution(lang: str, *, url: str | None = None) -> str:
    """User-facing IGDB credit (IGDB Commercial Usage Addendum §4)."""
    href = (url or _IGDB_HOME_URL).strip() or _IGDB_HOME_URL
    return t("igdb_attribution", lang, url=html.escape(href, quote=True))


_GAUGEDB_HOME_URL = "https://gaugedb.com"


def gaugedb_attribution(lang: str, *, url: str | None = None) -> str:
    """User-facing GaugeDB credit (agent-policy Attribution-Required)."""
    href = (url or _GAUGEDB_HOME_URL).strip() or _GAUGEDB_HOME_URL
    return t("gaugedb_attribution", lang, url=html.escape(href, quote=True))


_RGG_LAND_URL = "https://rgg.land"


def rgg_attribution(lang: str, *, url: str | None = None) -> str:
    """Credit for RGG Land public data used in {rgg_*} placeholders."""
    href = (url or _RGG_LAND_URL).strip() or _RGG_LAND_URL
    return t("rgg_attribution", lang, url=html.escape(href, quote=True))


# Where the viewer turns platform live notifications off (setup_done note).
_SETUP_ALERT_SETTINGS_URLS = {
    "kick": "https://kick.com/settings",
    "youtube": "https://www.youtube.com/account_notifications",
}

_PLATFORM_LABEL_KEYS = frozenset(
    {
        "twitch",
        "twitch_team",
        "youtube",
        "tiktok",
        "vkplay",
        "goodgame",
        "kick",
    }
)


def setup_alert_settings_note(platform: str | None, lang: str) -> str:
    """«Turn off duplicate alerts» line for setup_done, per stream platform."""
    plat = (platform or "twitch").strip().lower()
    if plat in ("", "twitch", "twitch_team"):
        return t("setup_alert_settings_twitch", lang)
    label = (
        t(f"platform_{plat}", lang) if plat in _PLATFORM_LABEL_KEYS else plat
    )
    url = _SETUP_ALERT_SETTINGS_URLS.get(plat, "")
    if url:
        return t("setup_alert_settings_link", lang, platform=label, url=url)
    return t("setup_alert_settings_generic", lang, platform=label)


def _plural_form(n: int, lang: str) -> str:
    """Return one|few|many for locale plural rules (en/it/es: one vs many; ru/uk: Slavic)."""
    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    n_abs = abs(int(n))
    if locale in ("ru", "uk"):
        n100 = n_abs % 100
        n10 = n_abs % 10
        if 11 <= n100 <= 14:
            return "many"
        if n10 == 1:
            return "one"
        if 2 <= n10 <= 4:
            return "few"
        return "many"
    return "one" if n_abs == 1 else "many"


def format_duration_hm(total_minutes: int, lang: str) -> str:
    """Human stream length: «2 часа 5 минут» / «2 hours 5 minutes»."""
    total = max(0, int(total_minutes))
    hours, minutes = divmod(total, 60)
    parts: list[str] = []
    if hours:
        unit = t(f"duration_unit_hour_{_plural_form(hours, lang)}", lang)
        parts.append(t("duration_n_unit", lang, n=hours, unit=unit))
    if minutes or not parts:
        unit = t(f"duration_unit_minute_{_plural_form(minutes, lang)}", lang)
        parts.append(t("duration_n_unit", lang, n=minutes, unit=unit))
    return " ".join(parts)


def t_bullet(key: str, lang: str, **kwargs: object) -> str:
    """Subscription list line: same copy as wizard notes, with a leading bullet."""
    return f"• {t(key, lang, **kwargs)}"


def placeholders_list_url(lang: str) -> str:
    from config import PUBLIC_BASE_URL

    if not PUBLIC_BASE_URL:
        return ""
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    return f"{PUBLIC_BASE_URL}/placeholders?lang={loc}"


def placeholders_link_html(lang: str) -> str:
    url = placeholders_list_url(lang)
    if not url:
        return html.escape(t("placeholders_link_unavailable", lang))
    label = html.escape(t("placeholders_link_label", lang))
    return f'<a href="{html.escape(url)}">{label}</a>'


def advanced_options_page_url(lang: str) -> str:
    from config import PUBLIC_BASE_URL

    if not PUBLIC_BASE_URL:
        return ""
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    return f"{PUBLIC_BASE_URL}/advanced?lang={loc}"


def advanced_options_link_html(lang: str) -> str:
    url = advanced_options_page_url(lang)
    label = html.escape(t("advanced_options_full_desc", lang))
    if not url:
        return label
    return f'<a href="{html.escape(url)}">{label}</a>'


def advanced_options_prompt_html(lang: str) -> str:
    return f"{t('advanced_options_prompt', lang)}\n{advanced_options_link_html(lang)}"


def advanced_options_intro_html(lang: str) -> str:
    intro = t("advanced_options_prompt", lang).rsplit("\n\n", 1)[-1]
    return f"{intro}\n{advanced_options_link_html(lang)}"


def wizard_editor_prompt_html(lang: str) -> str:
    """Create-wizard settings screen: same intro as the subscription editor."""
    return f"{t('wizard_editor_prompt', lang)}\n\n{advanced_options_intro_html(lang)}"


def channel_dup_keyboard(lang: str, sub_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("channel_dup_edit", lang),
                    callback_data=f"dup:edit:{sub_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("channel_dup_continue", lang),
                    callback_data="dup:continue",
                )
            ],
        ]
    )


def alert_dup_keyboard(lang: str, sub_id: int) -> InlineKeyboardMarkup:
    """Edit/continue for drops, game, and release create-time duplicates."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("channel_dup_edit", lang),
                    callback_data=f"alert_dup:edit:{sub_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("channel_dup_continue", lang),
                    callback_data="alert_dup:continue",
                )
            ],
        ]
    )


def btn(key: str, lang: str) -> str:
    return t(f"btn_{key}", lang)


def guide_url(lang: str) -> str:
    from config import PUBLIC_BASE_URL

    if not PUBLIC_BASE_URL:
        return ""
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    return f"{PUBLIC_BASE_URL}/guide?lang={loc}"


_WEBHOOK_DOCS_GITHUB = (
    "https://github.com/Marfa/twitch-telegram-bot/blob/main/docs/outbound-webhook.md"
)


def webhook_docs_url(lang: str = "") -> str:
    """Public contract page; falls back to GitHub when PUBLIC_BASE_URL is unset."""
    from config import PUBLIC_BASE_URL

    _ = lang  # reserved for localized HTML later
    if PUBLIC_BASE_URL:
        return f"{PUBLIC_BASE_URL}/webhook"
    return _WEBHOOK_DOCS_GITHUB


def webhook_docs_link_html(lang: str) -> str:
    url = webhook_docs_url(lang)
    label = html.escape(t("webhook_docs_link_label", lang))
    return f'<a href="{html.escape(url)}">{label}</a>'


def webhook_setup_html(lang: str) -> str:
    return t("webhook_setup", lang, docs_link=webhook_docs_link_html(lang))


def guide_keyboard(lang: str) -> InlineKeyboardMarkup | None:
    url = guide_url(lang)
    if not url:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(btn("guide", lang), url=url)],
            [dm_main_menu_button(lang)],
        ]
    )


def all_btn_texts(key: str) -> set[str]:
    return {btn(key, loc) for loc in SUPPORTED_LOCALES}


_BETA_COUNT_SUFFIX = re.compile(r" \(\d+/\d+\)$")


def beta_mode_btn(lang: str, enrolled: int, total: int) -> str:
    return f"{btn('beta_mode', lang)} ({enrolled}/{total})"


# Prior reply-keyboard labels still tapped on sticky clients (esp. Android)
# after a rename. Keep while any client may send the old text; natural keyboard
# refresh is enough — forced pulse is optional if aliases keep taps working.
_MENU_BUTTON_LEGACY: dict[str, tuple[str, ...]] = {
    "new": (
        "➕ Новая подписка",
        "➕ New subscription",
        "➕ Нова підписка",
        "➕ Nuova iscrizione",
    ),
    "import_twitch": (
        "⬇️ Импорт подписок",
        "⬇️ Import subscriptions",
        "⬇️ Імпорт підписок",
        "⬇️ Importa iscrizioni",
    ),
    "list": (
        "📋 Мои подписки",
        "📋 My subscriptions",
        "📋 Мої підписки",
        "📋 Le mie iscrizioni",
    ),
    "alert_history": (
        "📜 История оповещений",
        "📜 Alert history",
        "📜 Історія сповіщень",
        "📜 Cronologia avvisi",
    ),
    "create_schedule": (
        "📅 Управление расписанием",
        "📅 Manage schedule",
        "📅 Керування розкладом",
        "📅 Gestisci programma",
    ),
    "bot_settings": (
        "🤖 Настройки бота",
        "🤖 Bot settings",
        "🤖 Налаштування бота",
        "🤖 Impostazioni bot",
    ),
    "back_bot_settings": (
        "◀️ Настройки бота",
        "◀️ Bot settings",
        "◀️ Налаштування бота",
        "◀️ Impostazioni bot",
    ),
    "ignored_words": (
        "🚫 Игнорируемые слова",
        "🚫 Ignored words",
        "🚫 Ігноровані слова",
        "🚫 Parole ignorate",
    ),
    "whisper_alerts": (
        "📩 Оповещения об ЛС",
        "📩 Whisper alerts",
        "📩 Сповіщення про ОП",
        "📩 Avvisi whisper",
    ),
    "beta_mode": (
        "🧪 Бета-режим",
        "🧪 Beta mode",
        "🧪 Modalità beta",
    ),
    "sync_subs": (
        "🔄 Синхронизировать",
        "🔄 Синхронізувати",
    ),
    "auth_tokens": (
        "🔑 Токены авторизации",
        "🔑 Auth tokens",
        "🔑 Токени авторизації",
        "🔑 Token di autorizzazione",
    ),
    "topics_support": (
        "🗂 Поддержка топиков",
        "🗂 Topic support",
        "🗂 Підтримка топіків",
        "🗂 Supporto topic",
    ),
    "game_info": (
        "🎮 Информация об игре",
        "🎮 Game info",
        "🎮 Інформація про гру",
        "🎮 Info sul gioco",
    ),
    "default_alert_settings": (
        "⚙️ Настройки по умолчанию",
        "⚙️ Default settings",
        "⚙️ Налаштування за замовчуванням",
        "⚙️ Impostazioni predefinite",
    ),
    "channel_stats": (
        "📊 Статистика канала",
        "📊 Channel stats",
        "📊 Статистика каналу",
        "📊 Statistiche canale",
    ),
    "pause_notifications": (
        "⏸ Приостановить оповещения",
        "⏸ Pause notifications",
        "⏸ Призупинити сповіщення",
        "⏸ Metti in pausa le notifiche",
    ),
    "partner": (
        "🤝 Partner program",
        "🤝 Programma partner",
    ),
    "back": (
        "◀️ Menu principale",
    ),
}


def menu_button_texts(key: str) -> frozenset[str]:
    """Current locale labels plus legacy sticky-keyboard aliases."""
    texts = {btn(key, loc) for loc in SUPPORTED_LOCALES}
    texts.update(_MENU_BUTTON_LEGACY.get(key, ()))
    return frozenset(texts)


def is_menu_button(text: str) -> bool:
    if text in all_menu_buttons():
        return True
    stripped = _BETA_COUNT_SUFFIX.sub("", text)
    return stripped != text and stripped in menu_button_texts("beta_mode")


def all_menu_buttons() -> set[str]:
    keys = (
        "new",
        "import_twitch",
        "manage",
        "list",
        "edit",
        "delete",
        "cart",
        "pause_notifications",
        "feedback",
        "create_schedule",
        "alert_history",
        "other",
        "settings",
        "bot_settings",
        "language",
        "admin",
        "demo",
        "broadcast",
        "broadcast_new",
        "scheduled_broadcasts",
        "sent_broadcasts",
        "stats",
        "reload_locales",
        "back",
        "sys_notifications",
        "ignored_words",
        "whisper_alerts",
        "follow_monitor",
        "ai_clips",
        "channel_stats",
        "audio_watch",
        "game_info",
        "beta_mode",
        "sync_subs",
        "default_alert_settings",
        "team_work",
        "premium",
        "auth_tokens",
        "auth_tokens_revoke_twitch",
        "auth_tokens_revoke_donationalerts",
        "topics_support",
        "partner",
        "partner_stats",
        "partner_link",
        "partner_withdraw",
        "partner_withdrawals",
        "back_settings",
        "back_bot_settings",
        "admin_withdrawals",
        "watch",
        "chat",
    )
    out: set[str] = set()
    for k in keys:
        out.update(menu_button_texts(k))
    return out


def all_wizard_nav_buttons() -> set[str]:
    return {btn(k, loc) for k in ("wizard_back", "wizard_cancel") for loc in SUPPORTED_LOCALES}


def _reply_keyboard(rows: list[list[KeyboardButton]]) -> ReplyKeyboardMarkup:
    """Always-visible reply keyboard (hidden keyboards lose the client menu icon)."""
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def main_menu(
    lang: str, *, is_admin: bool = False, demo_active: bool = False
) -> ReplyKeyboardMarkup:
    from config import show_help_button

    rows = [
        [
            KeyboardButton(btn("new", lang)),
            KeyboardButton(btn("import_twitch", lang)),
        ],
        [
            KeyboardButton(btn("list", lang)),
            KeyboardButton(btn("alert_history", lang)),
        ],
        [
            KeyboardButton(btn("other", lang)),
            KeyboardButton(btn("settings", lang)),
        ],
    ]
    tail: list[KeyboardButton] = []
    if show_help_button():
        tail.append(KeyboardButton(btn("feedback", lang)))
    if demo_active:
        tail.append(KeyboardButton(btn("demo", lang)))
    elif is_admin:
        tail.append(KeyboardButton(btn("admin", lang)))
    rows.extend(_pair_reply_rows(tail))
    return _reply_keyboard(rows)


def _pair_reply_rows(buttons: list[KeyboardButton]) -> list[list[KeyboardButton]]:
    """Two buttons per row; a lone last button gets its own row."""
    rows: list[list[KeyboardButton]] = []
    i = 0
    while i + 1 < len(buttons):
        rows.append([buttons[i], buttons[i + 1]])
        i += 2
    if i < len(buttons):
        rows.append([buttons[i]])
    return rows


def subscriptions_menu(
    lang: str,
    *,
    cart: bool = False,
    pause_notifications: bool = False,
) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer subscriptions_menu_inline (sticky stays main)."""
    keys: list[str] = []
    if cart:
        keys.append("cart")
    if pause_notifications:
        keys.append("pause_notifications")
    keys.append("back")
    buttons = [KeyboardButton(btn(k, lang)) for k in keys]
    return _reply_keyboard(_pair_reply_rows(buttons))


def subscriptions_menu_inline(
    lang: str,
    *,
    delete: bool = False,
    cart: bool = False,
    pause_notifications: bool = False,
) -> InlineKeyboardMarkup:
    """Delete / Cart / Pause rows for My subscriptions list (delete on list only).

    ``delete`` stays full-width so the long label is not truncated on mobile.
    """
    rows: list[list[InlineKeyboardButton]] = []
    if delete:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("delete", lang), callback_data="menu_subs:delete"
                )
            ]
        )
    # cart / pause stay full-width — pause label does not fit half a row.
    if cart:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("cart", lang), callback_data="menu_subs:cart"
                )
            ]
        )
    if pause_notifications:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("pause_notifications", lang),
                    callback_data="menu_subs:pause",
                )
            ]
        )
    if not rows:
        return InlineKeyboardMarkup([])
    return InlineKeyboardMarkup(rows)


def _audio_watch_visible(db: object | None, user_id: int | None) -> bool:
    if db is None or not user_id:
        return False
    import beta as beta_features

    return beta_features.is_enabled(db, int(user_id), "audio-watch")


def other_menu(
    lang: str, *, user_id: int | None = None, db: object | None = None
) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard (feature exits / old clients). Prefer other_menu_inline."""
    from chat_webapp import stream_chat_reply_button

    def _kb(key: str) -> KeyboardButton:
        if key == "chat":
            return stream_chat_reply_button(lang, user_id=user_id)
        return KeyboardButton(btn(key, lang))

    # Pairs first; full-width long labels after «Об игре».
    rows = [
        [_kb("ai_clips"), _kb("vod_proxy")],
        [_kb("whisper_alerts"), _kb("create_schedule")],
        [_kb("chat"), _kb("game_info")],
        [_kb("follow_monitor")],
        [_kb("watch")],
        [_kb("channel_stats")],
    ]
    if _audio_watch_visible(db, user_id):
        rows.append([_kb("audio_watch")])
    rows.append([_kb("back")])
    return _reply_keyboard(rows)


def _pair_inline_rows(
    buttons: list[InlineKeyboardButton],
) -> list[list[InlineKeyboardButton]]:
    rows: list[list[InlineKeyboardButton]] = []
    i = 0
    while i + 1 < len(buttons):
        rows.append([buttons[i], buttons[i + 1]])
        i += 2
    if i < len(buttons):
        rows.append([buttons[i]])
    return rows


def other_menu_inline(
    lang: str, *, user_id: int | None = None, db: object | None = None
) -> InlineKeyboardMarkup:
    """Other features as a message — does not replace the main reply keyboard."""
    from chat_webapp import stream_chat_menu_inline_button

    def _btn(key: str) -> InlineKeyboardButton:
        if key == "chat":
            return stream_chat_menu_inline_button(
                lang, user_id=user_id, fallback_callback="menu_other:chat"
            )
        return InlineKeyboardButton(btn(key, lang), callback_data=f"menu_other:{key}")

    # Pairs first; full-width long labels after «Об игре».
    rows = [
        [_btn("ai_clips"), _btn("vod_proxy")],
        [_btn("whisper_alerts"), _btn("create_schedule")],
        [_btn("chat"), _btn("game_info")],
        [_btn("follow_monitor")],
        [_btn("watch")],
        [_btn("channel_stats")],
    ]
    if _audio_watch_visible(db, user_id):
        rows.append([_btn("audio_watch")])
    # No «Главное меню» — main reply keyboard stays; panel is just a picker.
    return InlineKeyboardMarkup(rows)


def settings_menu(
    lang: str, *, beta_enrolled: int = 0, beta_total: int = 0
) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer settings_menu_inline for Settings taps."""
    from config import show_partner_ui, show_premium_ui

    rows: list[list[KeyboardButton]] = []
    if show_premium_ui():
        rows.append(
            [
                KeyboardButton(btn("premium", lang)),
                KeyboardButton(btn("sync_subs", lang)),
            ]
        )
    else:
        rows.append([KeyboardButton(btn("sync_subs", lang))])
    rows.append(
        [
            KeyboardButton(btn("bot_settings", lang)),
            KeyboardButton(beta_mode_btn(lang, beta_enrolled, beta_total)),
        ]
    )
    # Full-width — label does not fit half a row on mobile.
    rows.append([KeyboardButton(btn("sys_notifications", lang))])
    if show_partner_ui():
        rows.append(
            [
                KeyboardButton(btn("partner", lang)),
                KeyboardButton(btn("back", lang)),
            ]
        )
    else:
        rows.append([KeyboardButton(btn("back", lang))])
    return _reply_keyboard(rows)


def settings_menu_inline(
    lang: str, *, beta_enrolled: int = 0, beta_total: int = 0
) -> InlineKeyboardMarkup:
    """Settings as a message — keeps the main reply keyboard unchanged."""
    from config import show_partner_ui, show_premium_ui

    rows: list[list[InlineKeyboardButton]] = []
    if show_premium_ui():
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium", lang), callback_data="menu_settings:premium"
                ),
                InlineKeyboardButton(
                    btn("sync_subs", lang), callback_data="menu_settings:sync_subs"
                ),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("sync_subs", lang), callback_data="menu_settings:sync_subs"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("bot_settings", lang), callback_data="menu_settings:bot_settings"
            ),
            InlineKeyboardButton(
                beta_mode_btn(lang, beta_enrolled, beta_total),
                callback_data="menu_settings:beta_mode",
            ),
        ]
    )
    # Full-width — label does not fit half a row on mobile.
    rows.append(
        [
            InlineKeyboardButton(
                btn("sys_notifications", lang),
                callback_data="menu_settings:sys_notifications",
            )
        ]
    )
    if show_partner_ui():
        rows.append(
            [
                InlineKeyboardButton(
                    btn("partner", lang), callback_data="menu_settings:partner"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def bot_settings_menu(lang: str) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer bot_settings_menu_inline."""
    rows = _pair_reply_rows(
        [
            KeyboardButton(btn("ignored_words", lang)),
            KeyboardButton(btn("language", lang)),
            KeyboardButton(btn("auth_tokens", lang)),
            KeyboardButton(btn("topics_support", lang)),
        ]
    )
    # Full width: «Командная работа» overflows a half-row on a phone.
    rows.append([KeyboardButton(btn("team_work", lang))])
    rows.append([KeyboardButton(btn("default_alert_settings", lang))])
    rows.append([KeyboardButton(btn("back_settings", lang))])
    return _reply_keyboard(rows)


def bot_settings_menu_inline(lang: str) -> InlineKeyboardMarkup:
    """Bot settings panel — does not replace the main reply keyboard."""
    buttons = [
        InlineKeyboardButton(
            btn("ignored_words", lang),
            callback_data="menu_bot_settings:ignored_words",
        ),
        InlineKeyboardButton(
            btn("language", lang), callback_data="menu_bot_settings:language"
        ),
        InlineKeyboardButton(
            btn("auth_tokens", lang), callback_data="menu_bot_settings:auth_tokens"
        ),
        InlineKeyboardButton(
            btn("topics_support", lang),
            callback_data="menu_bot_settings:topics_support",
        ),
    ]
    rows = _pair_inline_rows(buttons)
    rows.append(
        [
            InlineKeyboardButton(
                btn("team_work", lang),
                callback_data="menu_bot_settings:team",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("default_alert_settings", lang),
                callback_data="menu_bot_settings:default_alert_settings",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("back_settings", lang), callback_data="menu_bot_settings:back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def topics_support_keyboard(
    lang: str,
    *,
    enabled: bool,
    callback_data: str = "topics:toggle",
    with_main_menu: bool = False,
    with_back_bot_settings: bool = False,
) -> InlineKeyboardMarkup:
    mark = "✅ " if enabled else "⬜️ "
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                mark + t("topics_support_toggle", lang),
                callback_data=callback_data,
            )
        ]
    ]
    if with_back_bot_settings:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("back_bot_settings", lang),
                    callback_data="menu_bot_settings:show",
                )
            ]
        )
    if with_main_menu:
        rows.append([dm_main_menu_button(lang)])
    return InlineKeyboardMarkup(rows)


def topics_intro_keyboard(lang: str) -> InlineKeyboardMarkup:
    """One-time offer after first alert — checkbox off by default."""
    return topics_support_keyboard(
        lang,
        enabled=False,
        callback_data="topics:intro_toggle",
        with_main_menu=True,
    )


def topics_support_delete_keyboard(
    lang: str, *, from_intro: bool = False
) -> InlineKeyboardMarkup:
    """Ask whether to delete Telegram topics when turning topic support off."""
    prefix = "topics:intro_delete_" if from_intro else "topics:delete_"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("topics_support_delete_yes", lang),
                    callback_data=prefix + "yes",
                )
            ],
            [
                InlineKeyboardButton(
                    t("topics_support_delete_no", lang),
                    callback_data=prefix + "no",
                )
            ],
        ]
    )


def auth_tokens_menu(lang: str) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer auth_tokens_menu_inline."""
    return _reply_keyboard(
        [
            [KeyboardButton(btn("auth_tokens_revoke_twitch", lang))],
            [KeyboardButton(btn("auth_tokens_revoke_donationalerts", lang))],
            [KeyboardButton(btn("back_bot_settings", lang))],
        ]
    )


def auth_tokens_menu_inline(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("auth_tokens_revoke_twitch", lang),
                    callback_data="menu_auth:revoke_twitch",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("auth_tokens_revoke_donationalerts", lang),
                    callback_data="menu_auth:revoke_donationalerts",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("back_bot_settings", lang),
                    callback_data="menu_auth:back",
                )
            ],
        ]
    )


def partner_menu(lang: str) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer partner_menu_inline."""
    return _reply_keyboard(
        [
            [
                KeyboardButton(btn("partner_stats", lang)),
                KeyboardButton(btn("partner_link", lang)),
            ],
            [
                KeyboardButton(btn("partner_withdraw", lang)),
                KeyboardButton(btn("partner_withdrawals", lang)),
            ],
            [
                KeyboardButton(btn("back_settings", lang)),
            ],
        ]
    )


def partner_menu_inline(lang: str) -> InlineKeyboardMarkup:
    rows = _pair_inline_rows(
        [
            InlineKeyboardButton(
                btn("partner_stats", lang), callback_data="menu_partner:stats"
            ),
            InlineKeyboardButton(
                btn("partner_link", lang), callback_data="menu_partner:link"
            ),
            InlineKeyboardButton(
                btn("partner_withdraw", lang), callback_data="menu_partner:withdraw"
            ),
            InlineKeyboardButton(
                btn("partner_withdrawals", lang),
                callback_data="menu_partner:withdrawals",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("back_settings", lang), callback_data="menu_partner:back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


PREMIUM_STARS_CARD_URL = "https://donatov.net/telegram-stars"


def premium_buy_stars_card_button(lang: str) -> InlineKeyboardButton | None:
    """RU-only external link to buy Telegram Stars with an RF card."""
    if lang != "ru":
        return None
    return InlineKeyboardButton(
        btn("premium_buy_stars_card", lang),
        url=PREMIUM_STARS_CARD_URL,
    )


def premium_invoice_link_keyboard(
    lang: str, *, pay_label: str, pay_url: str
) -> InlineKeyboardMarkup:
    """Stars invoice CTA; for locale ru also «Купить Stars картой РФ»."""
    rows: list[list[InlineKeyboardButton]] = []
    card = premium_buy_stars_card_button(lang)
    if card is not None:
        rows.append([card])
    rows.append([InlineKeyboardButton(pay_label, url=pay_url)])
    return InlineKeyboardMarkup(rows)


def premium_actions_keyboard(
    lang: str,
    *,
    show_trial: bool = True,
    show_plans: bool = True,
    show_features: bool = True,
    show_owned: bool = False,
    show_gift: bool = False,
    show_refund: bool = False,
    user_id: int | None = None,
) -> InlineKeyboardMarkup:
    from premium import stars_feature_price, stars_lifetime_price, stars_price, stars_year_price

    rows: list[list[InlineKeyboardButton]] = []
    if show_refund:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_refund", lang), callback_data="premium:refund"
                )
            ]
        )
    # RU-only: buy Telegram Stars via RF card (external). Before trial.
    card = premium_buy_stars_card_button(lang)
    if card is not None:
        rows.append([card])
    if show_trial:
        rows.append(
            [InlineKeyboardButton(btn("premium_trial", lang), callback_data="premium:trial")]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("premium_get_free", lang), callback_data="premium:get_free"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("premium_channel", lang), callback_data="premium:channel"
            )
        ]
    )
    if show_plans:
        rows.append(
            [
                InlineKeyboardButton(
                    t("btn_premium_month", lang, stars=stars_price(user_id)),
                    callback_data="premium:month",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    t("btn_premium_year", lang, stars=stars_year_price(user_id)),
                    callback_data="premium:year",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    t("btn_premium_lifetime", lang, stars=stars_lifetime_price(user_id)),
                    callback_data="premium:life",
                )
            ]
        )
    if show_features:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_features", lang), callback_data="premium:features"
                )
            ]
        )
    if show_owned:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_owned", lang), callback_data="premium:owned"
                )
            ]
        )
    if show_gift:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_gift", lang), callback_data="premium:gift"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def premium_get_free_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_label", lang), callback_data="premium:label"
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_marfapr", lang), callback_data="premium:marfapr"
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang), callback_data="premium:feat_back"
                )
            ],
        ]
    )


def premium_label_keyboard(lang: str, *, enabled: bool) -> InlineKeyboardMarkup:
    mark = "✅ " if enabled else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{mark}{btn('premium_label', lang)}",
                    callback_data="premium:label_toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang), callback_data="premium:feat_back"
                )
            ],
        ]
    )


def premium_gift_keyboard(lang: str, *, user_id: int | None = None) -> InlineKeyboardMarkup:
    from premium import stars_lifetime_price, stars_price, stars_year_price

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("btn_premium_gift_month", lang, stars=stars_price(user_id)),
                    callback_data="premium:gift_month",
                )
            ],
            [
                InlineKeyboardButton(
                    t("btn_premium_gift_year", lang, stars=stars_year_price(user_id)),
                    callback_data="premium:gift_year",
                )
            ],
            [
                InlineKeyboardButton(
                    t(
                        "btn_premium_gift_life",
                        lang,
                        stars=stars_lifetime_price(user_id),
                    ),
                    callback_data="premium:gift_life",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang), callback_data="premium:feat_back"
                )
            ],
        ]
    )


def premium_month_renew_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_month_once", lang),
                    callback_data="premium:month_once",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_month_sub", lang),
                    callback_data="premium:month_sub",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang), callback_data="premium:feat_back"
                )
            ],
        ]
    )


def premium_features_keyboard(
    lang: str,
    selected: set[str],
    *,
    user_id: int | None = None,
    owned: set[str] | None = None,
    pay_stars: int | None = None,
) -> InlineKeyboardMarkup:
    from config import PREMIUM_FREE_ACTIVE_LIMIT
    from premium import feature_label_key, purchasable_feature_ids, stars_feature_price

    owned = owned or set()
    rows: list[list[InlineKeyboardButton]] = []
    for fid in purchasable_feature_ids():
        if fid in owned:
            continue
        mark = "✅" if fid in selected else "⬜️"
        label = t(
            feature_label_key(fid),
            lang,
            free_limit=PREMIUM_FREE_ACTIVE_LIMIT,
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark} {label}",
                    callback_data=f"premium:feat_toggle:{fid}",
                )
            ]
        )
    n = len(selected)
    total = (
        max(0, int(pay_stars))
        if pay_stars is not None
        else n * stars_feature_price(user_id)
    )
    if n > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    t("btn_premium_feat_pay", lang, stars=total),
                    callback_data="premium:feat_pay",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("premium_feat_back", lang), callback_data="premium:feat_back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def premium_refund_list_keyboard(
    lang: str, items: list[tuple[int, str]]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for purchase_id, label in items:
        rows.append(
            [
                InlineKeyboardButton(
                    label,
                    callback_data=f"premium:refund_pick:{int(purchase_id)}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("premium_feat_back", lang), callback_data="premium:feat_back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def premium_refund_confirm_keyboard(
    lang: str, purchase_id: int
) -> InlineKeyboardMarkup:
    pid = int(purchase_id)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_refund_yes", lang),
                    callback_data=f"premium:refund_yes:{pid}",
                ),
                InlineKeyboardButton(
                    btn("premium_refund_no", lang),
                    callback_data=f"premium:refund_no:{pid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang),
                    callback_data="premium:refund",
                )
            ],
        ]
    )


def premium_owned_keyboard(
    lang: str,
    *,
    stars_cancelable: bool,
    feature_ids: list[str],
    channel_cancelable: list[tuple[str, str]] | None = None,
) -> InlineKeyboardMarkup:
    from config import PREMIUM_FREE_ACTIVE_LIMIT
    from premium import feature_label_key

    rows: list[list[InlineKeyboardButton]] = []
    if stars_cancelable:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_cancel_stars", lang),
                    callback_data="premium:cancel",
                )
            ]
        )
    for fid in feature_ids:
        name = t(
            feature_label_key(fid),
            lang,
            free_limit=PREMIUM_FREE_ACTIVE_LIMIT,
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"{btn('premium_cancel_feat', lang)} — {name}",
                    callback_data=f"premium:cancel_feat:{fid}",
                )
            ]
        )
    for tid, label in channel_cancelable or []:
        rows.append(
            [
                InlineKeyboardButton(
                    f"{btn('premium_cancel_channel', lang)} — {label}",
                    callback_data=f"premium:cancel_channel:{tid}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("premium_feat_back", lang), callback_data="premium:feat_back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def premium_gate_keyboard(
    lang: str,
    *,
    first_step: bool,
    buy_feature_id: str | None = None,
    buy_stars: int | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if buy_feature_id and buy_stars is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    t(
                        "btn_premium_gate_buy_feat",
                        lang,
                        stars=int(buy_stars),
                    ),
                    callback_data="premium_gate:buy_feat",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_get", lang), callback_data="premium_gate:get"
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_get", lang), callback_data="premium_gate:get"
                )
            ]
        )
    if first_step:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="premium_gate:cancel"
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_skip", lang), callback_data="premium_gate:skip"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def premium_cancel_reason_keyboard(
    lang: str, *, kind: str, target: str = ""
) -> InlineKeyboardMarkup:
    """kind: stars | feat | channel. target: feature_id or twitch_user_id."""
    prefix = f"premium:cancel_reason:{kind}:{target}:"
    rows = [
        [
            InlineKeyboardButton(
                btn("premium_cancel_reason_price", lang),
                callback_data=f"{prefix}price",
            )
        ],
        [
            InlineKeyboardButton(
                btn("premium_cancel_reason_no_value", lang),
                callback_data=f"{prefix}no_value",
            )
        ],
        [
            InlineKeyboardButton(
                btn("premium_cancel_reason_temporary", lang),
                callback_data=f"{prefix}temporary",
            )
        ],
        [
            InlineKeyboardButton(
                btn("premium_cancel_reason_other", lang),
                callback_data=f"{prefix}other",
            )
        ],
        [
            InlineKeyboardButton(
                btn("premium_skip", lang), callback_data=f"{prefix}skip"
            )
        ],
        [
            InlineKeyboardButton(
                btn("premium_feat_back", lang), callback_data="premium:owned"
            )
        ],
    ]
    return InlineKeyboardMarkup(rows)


def premium_cancel_reason_other_keyboard(
    lang: str, *, kind: str, target: str = ""
) -> InlineKeyboardMarkup:
    """Free-text follow-up after «Other»: skip writing or back to reason list."""
    prefix = f"premium:cancel_reason:{kind}:{target}:"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_skip", lang),
                    callback_data=f"{prefix}other_skip",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang),
                    callback_data=f"{prefix}back_ask",
                )
            ],
        ]
    )


def premium_trial_offer_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_trial", lang),
                    callback_data="premium:trial",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_trial_offer_later", lang),
                    callback_data="premium:trial_offer_dismiss",
                )
            ],
            [dm_main_menu_button(lang)],
        ]
    )


def premium_trial_winback_keyboard(
    lang: str, *, show_month: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                btn("premium_features", lang),
                callback_data="premium:features",
            )
        ]
    ]
    if show_month:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("premium_get", lang),
                    callback_data="premium:month",
                )
            ]
        )
    rows.append([dm_main_menu_button(lang)])
    return InlineKeyboardMarkup(rows)


def premium_intent_all_plans_keyboard(lang: str) -> list[list[InlineKeyboardButton]]:
    """Footer row for feature-first intent screen."""
    return [
        [
            InlineKeyboardButton(
                btn("premium_intent_all_plans", lang),
                callback_data="premium:feat_back",
            )
        ]
    ]


def import_mode_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("import_mode_sync", lang), callback_data="import_mode:sync")],
            [InlineKeyboardButton(t("import_mode_once", lang), callback_data="import_mode:once")],
        ]
    )


def sync_settings_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("sync_now", lang), callback_data="sync:now")],
            [InlineKeyboardButton(t("sync_change_period", lang), callback_data="sync:period")],
            [InlineKeyboardButton(t("sync_disable", lang), callback_data="sync:disable")],
        ]
    )


def admin_menu(lang: str) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer admin_menu_inline for Admin taps."""
    from config import show_partner_ui

    buttons = [
        KeyboardButton(btn("broadcast", lang)),
        KeyboardButton(btn("stats", lang)),
        KeyboardButton(btn("reload_locales", lang)),
    ]
    if show_partner_ui():
        buttons.append(KeyboardButton(btn("admin_withdrawals", lang)))
    buttons.append(KeyboardButton(btn("demo", lang)))
    rows = _pair_reply_rows(buttons)
    rows.append([KeyboardButton(btn("back", lang))])
    return _reply_keyboard(rows)


def admin_menu_inline(
    lang: str, *, demo_active: bool = False
) -> InlineKeyboardMarkup:
    """Admin tools as a message — keeps the main reply keyboard unchanged.

    In demo mode only the Demo toggle is shown (exit); full tools stay hidden.
    """
    from config import show_partner_ui

    if demo_active:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        btn("demo", lang), callback_data="menu_admin:demo"
                    )
                ]
            ]
        )
    keys = ["broadcast", "stats", "subscription", "reload_locales"]
    if show_partner_ui():
        keys.append("admin_withdrawals")
    keys.append("demo")
    buttons = [
        InlineKeyboardButton(btn(k, lang), callback_data=f"menu_admin:{k}")
        for k in keys
    ]
    return InlineKeyboardMarkup(_pair_inline_rows(buttons))


def withdrawal_actions_keyboard(withdrawal_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("btn_wd_paid", lang),
                    callback_data=f"ref_wd:paid:{withdrawal_id}",
                ),
                InlineKeyboardButton(
                    t("btn_wd_reject", lang),
                    callback_data=f"ref_wd:reject:{withdrawal_id}",
                ),
            ]
        ]
    )


def broadcast_menu(lang: str) -> ReplyKeyboardMarkup:
    """Legacy reply keyboard. Prefer broadcast_menu_inline."""
    buttons = [
        KeyboardButton(btn("broadcast_new", lang)),
        KeyboardButton(btn("scheduled_broadcasts", lang)),
        KeyboardButton(btn("sent_broadcasts", lang)),
        KeyboardButton(btn("back", lang)),
    ]
    return _reply_keyboard(_pair_reply_rows(buttons))


def broadcast_menu_inline(lang: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            btn("broadcast_new", lang), callback_data="menu_broadcast:broadcast_new"
        ),
        InlineKeyboardButton(
            btn("scheduled_broadcasts", lang),
            callback_data="menu_broadcast:scheduled_broadcasts",
        ),
        InlineKeyboardButton(
            btn("sent_broadcasts", lang),
            callback_data="menu_broadcast:sent_broadcasts",
        ),
        InlineKeyboardButton(btn("back", lang), callback_data="menu_broadcast:back"),
    ]
    return InlineKeyboardMarkup(_pair_inline_rows(buttons))


def dm_main_menu_button(lang: str) -> InlineKeyboardButton:
    """Restore sticky reply menu after an inline-only system DM."""
    return InlineKeyboardButton(
        btn("broadcast_main_menu", lang),
        callback_data="dm_menu",
    )


def dm_main_menu_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[dm_main_menu_button(lang)]])


def setup_done_keyboard(sub_id: int, lang: str) -> InlineKeyboardMarkup:
    """Inline actions on «Setup complete» (test alert + restore main menu)."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("setup_test_alert", lang),
                    callback_data=f"setup_test:{int(sub_id)}",
                )
            ],
            [dm_main_menu_button(lang)],
        ]
    )


def edit_updated_keyboard(
    sub_id: int, lang: str, *, show_test: bool = False
) -> InlineKeyboardMarkup:
    """Inline actions on «Subscription updated» (continue/finish edit + test)."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                btn("edit_continue", lang),
                callback_data=f"edit:{int(sub_id)}",
            )
        ],
        [
            InlineKeyboardButton(
                t("wizard_draft_finish", lang),
                callback_data=f"wzfinish:{int(sub_id)}",
            )
        ],
    ]
    if show_test:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("setup_test_alert", lang),
                    callback_data=f"setup_test:{int(sub_id)}",
                )
            ]
        )
    rows.append([dm_main_menu_button(lang)])
    return InlineKeyboardMarkup(rows)


def broadcast_feedback_keyboard(
    broadcast_id: int, up_count: int, down_count: int, lang: str
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"👍 {up_count}",
                    callback_data=f"bcf:up:{broadcast_id}",
                ),
                InlineKeyboardButton(
                    f"👎 {down_count}",
                    callback_data=f"bcf:down:{broadcast_id}",
                ),
            ],
            [dm_main_menu_button(lang)],
        ]
    )


def wizard_menu(lang: str, *, back: bool = True) -> ReplyKeyboardMarkup:
    """Legacy reply Cancel/Back. Prefer wizard_nav_inline (sticky stays main)."""
    row = [KeyboardButton(btn("wizard_cancel", lang))]
    if back:
        row.insert(0, KeyboardButton(btn("wizard_back", lang)))
    return _reply_keyboard([row])


def wizard_nav_inline(lang: str, *, back: bool = True) -> InlineKeyboardMarkup:
    """Wizard Cancel/Back as inline — keeps the main reply keyboard unchanged."""
    row: list[InlineKeyboardButton] = []
    if back:
        row.append(
            InlineKeyboardButton(
                btn("wizard_back", lang), callback_data="wizard_nav:back"
            )
        )
    row.append(
        InlineKeyboardButton(
            btn("wizard_cancel", lang), callback_data="wizard_nav:cancel"
        )
    )
    return InlineKeyboardMarkup([row])


def admin_wizard_menu(lang: str, *, back: bool = True) -> InlineKeyboardMarkup:
    """Admin broadcast wizard nav — inline only (same as wizard_nav_inline)."""
    return wizard_nav_inline(lang, back=back)


# --- Private-chat screen registry -------------------------------------------
#
# Which keyboard a private-chat screen posts, and whether it is sticky, is
# declared here once. bot_helpers (sticky coercion), dm_topics (alert topic
# strip) and self_check (escape hatch) read this registry instead of deriving
# the rule from markup contents. Product rule: .cursor/rules/reply-keyboard.mdc.
#
# Add a screen by adding one Screen below. A builder named ``*_menu`` or
# ``*_menu_inline`` without a declaration fails self_check.

NAV_SCREEN_BUILDER_RE = re.compile(r"^[a-z0-9_]*menu(?:_inline)?$")

# Builders for a declared screen under another name.
SCREEN_BUILDER_ALIASES: frozenset[str] = frozenset({"admin_wizard_menu"})


@dataclass(frozen=True)
class Screen:
    """One private-chat navigation screen and the keyboard it posts.

    kind: "reply" posts a ReplyKeyboardMarkup, "inline" posts an InlineKeyboardMarkup.
    sticky: the always-visible reply keyboard of the private chat (main menu only).
    callback_prefix: inline screens — callbacks that open the panel.
    variants: builder arguments that name this screen (optional rows, roles).
    """

    key: str
    kind: str
    builder: Callable[..., Any]
    sticky: bool = False
    callback_prefix: str | None = None
    variants: Mapping[str, tuple[Any, ...]] = field(default_factory=dict)

    def arg_sets(self) -> list[dict[str, Any]]:
        """Every builder argument combination that builds this screen."""
        names = list(self.variants)
        if not names:
            return [{}]
        combos = itertools.product(*(self.variants[name] for name in names))
        return [dict(zip(names, combo, strict=True)) for combo in combos]


_SCREENS: tuple[Screen, ...] = (
    Screen(
        "main_menu",
        "reply",
        main_menu,
        sticky=True,
        variants={"is_admin": (False, True), "demo_active": (False, True)},
    ),
    Screen("other_menu", "reply", other_menu),
    Screen(
        "subscriptions_menu",
        "reply",
        subscriptions_menu,
        variants={"cart": (False, True), "pause_notifications": (False, True)},
    ),
    Screen("settings_menu", "reply", settings_menu),
    Screen("bot_settings_menu", "reply", bot_settings_menu),
    Screen("admin_menu", "reply", admin_menu),
    Screen("broadcast_menu", "reply", broadcast_menu),
    Screen("partner_menu", "reply", partner_menu),
    Screen("auth_tokens_menu", "reply", auth_tokens_menu),
    Screen("wizard_menu", "reply", wizard_menu, variants={"back": (True, False)}),
    Screen(
        "other_inline",
        "inline",
        other_menu_inline,
        callback_prefix="menu_other:",
    ),
    Screen(
        "settings_inline",
        "inline",
        settings_menu_inline,
        callback_prefix="menu_settings:",
    ),
    Screen(
        "bot_settings_inline",
        "inline",
        bot_settings_menu_inline,
        callback_prefix="menu_bot_settings:",
    ),
    Screen("admin_inline", "inline", admin_menu_inline, callback_prefix="menu_admin:"),
    Screen(
        "subscriptions_inline",
        "inline",
        subscriptions_menu_inline,
        callback_prefix="menu_subs:",
        variants={"cart": (True,)},
    ),
    Screen(
        "broadcast_inline",
        "inline",
        broadcast_menu_inline,
        callback_prefix="menu_broadcast:",
    ),
    Screen("partner_inline", "inline", partner_menu_inline, callback_prefix="menu_partner:"),
    Screen(
        "auth_tokens_inline",
        "inline",
        auth_tokens_menu_inline,
        callback_prefix="menu_auth:",
    ),
    Screen(
        "wizard_inline",
        "inline",
        wizard_nav_inline,
        callback_prefix="wizard_nav:",
        variants={"back": (True, False)},
    ),
)

SCREEN_REGISTRY: Mapping[str, Screen] = MappingProxyType(
    {spec.key: spec for spec in _SCREENS}
)


def build_screen(key: str, lang: str, **kwargs: Any) -> Any:
    """Build a declared screen for ``lang``; omitted rows take their first variant."""
    spec = SCREEN_REGISTRY[key]
    args: dict[str, Any] = {
        name: values[0] for name, values in spec.variants.items()
    }
    args.update(kwargs)
    return spec.builder(lang, **args)


def sticky_screen_keys() -> frozenset[str]:
    """Screens declared to post the always-visible reply keyboard."""
    return frozenset(spec.key for spec in _SCREENS if spec.sticky)


def screen_is_sticky(key: str | None) -> bool:
    return key is not None and key in sticky_screen_keys()


def inline_screen_callback_prefixes() -> tuple[str, ...]:
    """Callback prefixes of the declared inline panels."""
    return tuple(
        spec.callback_prefix
        for spec in _SCREENS
        if spec.callback_prefix is not None
    )


def _reply_signature(markup: ReplyKeyboardMarkup) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(button.text for button in row) for row in markup.keyboard)


def screen_key_for_markup(markup: Any, *, sticky_only: bool = False) -> str | None:
    """Declared screen key for a built markup, or None when no screen declares it.

    Reply screens match on their button rows over every supported locale, so a
    caller that posts ``main_menu(lang, …)`` without ``lang=`` is still known.
    Inline screens match on their declared callback prefix.
    """
    if isinstance(markup, ReplyKeyboardMarkup):
        signature = _reply_signature(markup)
        for spec in _SCREENS:
            if spec.kind != "reply" or (sticky_only and not spec.sticky):
                continue
            for loc in SUPPORTED_LOCALES:
                for args in spec.arg_sets():
                    if signature == _reply_signature(spec.builder(loc, **args)):
                        return spec.key
        return None
    if isinstance(markup, InlineKeyboardMarkup):
        hits: dict[str, int] = {}
        for row in markup.inline_keyboard:
            for button in row:
                data = button.callback_data
                if not data:
                    continue
                for spec in _SCREENS:
                    if spec.callback_prefix and data.startswith(spec.callback_prefix):
                        hits[spec.key] = hits.get(spec.key, 0) + 1
        if not hits:
            return None
        return max(hits, key=lambda key: hits[key])
    return None


def screen_escape_labels() -> set[str]:
    """Button labels of every declared screen, over every supported locale."""
    labels: set[str] = set()
    for spec in _SCREENS:
        for loc in SUPPORTED_LOCALES:
            markup = build_screen(spec.key, loc)
            rows = getattr(markup, "keyboard", None) or markup.inline_keyboard
            for row in rows:
                for button in row:
                    if button.text:
                        labels.add(button.text)
    return labels


def language_keyboard(lang: str | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("English", callback_data="lang:en"),
            InlineKeyboardButton("Русский", callback_data="lang:ru"),
        ],
        [
            InlineKeyboardButton("Українська", callback_data="lang:uk"),
            InlineKeyboardButton("Italiano", callback_data="lang:it"),
        ],
        [
            InlineKeyboardButton("Español", callback_data="lang:es"),
        ],
    ]
    if lang:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="lang:cancel"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def welcome_start_keyboard(lang: str) -> InlineKeyboardMarkup:
    """Inline CTAs on ``start_welcome`` (reply menu is pulsed separately)."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("welcome_new", lang),
                    callback_data="welcome_start:new",
                ),
                InlineKeyboardButton(
                    btn("welcome_help", lang),
                    callback_data="welcome_start:help",
                ),
            ]
        ]
    )


def welcome_demo_keyboard(
    lang: str, sub_id: int, *, enabled: bool = False
) -> InlineKeyboardMarkup:
    first = (
        InlineKeyboardButton(
            btn("welcome_demo_edit", lang),
            callback_data=f"edit:{sub_id}",
        )
        if enabled
        else InlineKeyboardButton(
            btn("welcome_demo_enable", lang),
            callback_data=f"welcome_en:{sub_id}",
        )
    )
    delete = InlineKeyboardButton(
        btn("welcome_demo_delete", lang),
        callback_data=f"welcome_del:{sub_id}",
    )
    # Enable/edit + delete on one row so soft-exit (delete) is as visible as opt-in.
    return InlineKeyboardMarkup([[first, delete]])


def welcome_demo_offer_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("welcome_demo_offer_yes", lang),
                    callback_data="welcome_offer:yes",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("welcome_demo_offer_new", lang),
                    callback_data="welcome_offer:new",
                ),
                InlineKeyboardButton(
                    btn("welcome_demo_offer_no", lang),
                    callback_data="welcome_offer:no",
                ),
            ],
        ]
    )


def premium_early_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_early_continue", lang),
                    callback_data="premium_early:continue",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_early_back", lang),
                    callback_data="premium_early:back",
                )
            ],
        ]
    )


def watch_cats_nav_keyboard(
    lang: str, *, has_cats: bool, show_recommended: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if show_recommended:
        rows.append(
            [
                InlineKeyboardButton(
                    t("watch_cats_recommended", lang),
                    callback_data="watch_cat:recommended",
                )
            ]
        )
    if has_cats:
        rows.append(
            [InlineKeyboardButton(t("watch_cats_clear", lang), callback_data="watch_cat:clear")]
        )
    rows.append(
        [InlineKeyboardButton(btn("wizard_cancel", lang), callback_data="watch_nav:cancel")]
    )
    return InlineKeyboardMarkup(rows)


def sync_unfollow_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("sync_unfollow_yes", lang), callback_data="sync_unfollow:yes"
                ),
                InlineKeyboardButton(
                    t("sync_unfollow_no", lang), callback_data="sync_unfollow:no"
                ),
            ]
        ]
    )


def delete_all_confirm_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("delete_all_yes", lang), callback_data="delete_all:yes"
                ),
                InlineKeyboardButton(
                    t("delete_all_no", lang), callback_data="delete_all:no"
                ),
            ]
        ]
    )


def _watch_nav_row(lang: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(btn("wizard_back", lang), callback_data="watch_nav:back"),
        InlineKeyboardButton(btn("wizard_cancel", lang), callback_data="watch_nav:cancel"),
    ]


def watch_cats_pick_keyboard(
    lang: str,
    cats: list[dict[str, str]],
    *,
    companies: dict[str, str] | None = None,
) -> InlineKeyboardMarkup:
    from collections import Counter

    name_counts = Counter(
        str(c.get("name") or "").strip().casefold()
        for c in cats
        if str(c.get("name") or "").strip()
    )
    rows: list[list[InlineKeyboardButton]] = []
    for i, c in enumerate(cats):
        name = str(c.get("name") or "?").strip() or "?"
        label = name
        if name_counts[name.casefold()] > 1:
            company = (companies or {}).get(str(c.get("id") or ""))
            if company:
                label = f"{name} ({company})"
        rows.append(
            [
                InlineKeyboardButton(
                    label[:64],
                    callback_data=f"watch_cat:pick:{i}",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def drops_game_pick_keyboard(
    lang: str, cats: list[dict[str, str]]
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                (c.get("name") or "?")[:64],
                callback_data=f"drops_game:pick:{i}",
            )
        ]
        for i, c in enumerate(cats)
    ]
    return InlineKeyboardMarkup(rows)


def drops_catalog_keyboard(
    lang: str,
    campaigns: list[dict[str, str]],
    *,
    digest_enabled: bool = False,
    page: int = 0,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    mark = "✅ " if digest_enabled else "⬜️ "
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                mark + t("drops_digest_checkbox", lang),
                callback_data="drops_digest:toggle",
            )
        ]
    ]
    total = len(campaigns)
    pages = max(1, (total + max(1, page_size) - 1) // max(1, page_size))
    page = max(0, min(int(page), pages - 1))
    start = page * page_size
    chunk = campaigns[start : start + page_size]
    for i, c in enumerate(chunk):
        game = (c.get("game_name") or "").strip()
        name = (c.get("name") or c.get("id") or "?").strip()
        label = f"{game} — {name}" if game else name
        rows.append(
            [
                InlineKeyboardButton(
                    label[:64],
                    callback_data=f"drops_camp:pick:{start + i}",
                )
            ]
        )
    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton("‹", callback_data=f"drops_camp:page:{page - 1}")
            )
        nav.append(
            InlineKeyboardButton(
                f"{page + 1}/{pages}",
                callback_data="drops_camp:noop",
            )
        )
        if page < pages - 1:
            nav.append(
                InlineKeyboardButton("›", callback_data=f"drops_camp:page:{page + 1}")
            )
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang),
                callback_data="drops_camp:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def watch_filters_keyboard(
    lang: str,
    *,
    want_tags: bool,
    want_viewers: bool,
    want_language: bool,
    want_mature: bool,
) -> InlineKeyboardMarkup:
    def _row(flag: bool, label_key: str, key: str) -> list[InlineKeyboardButton]:
        mark = "✅ " if flag else "⬜️ "
        return [
            InlineKeyboardButton(
                mark + t(label_key, lang),
                callback_data=f"watch_filt:toggle:{key}",
            )
        ]

    rows = [
        _row(want_tags, "watch_filt_tags", "tags"),
        _row(want_viewers, "watch_filt_viewers", "viewers"),
        _row(want_language, "watch_filt_language", "language"),
        _row(want_mature, "watch_filt_mature", "mature"),
        [
            InlineKeyboardButton(
                t("watch_filt_next", lang), callback_data="watch_filt:next"
            )
        ],
        _watch_nav_row(lang),
    ]
    return InlineKeyboardMarkup(rows)


def watch_viewers_keyboard(lang: str, *, show_nav: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(t("watch_viewers_any", lang), callback_data="watch_viewers:any")],
    ]
    if show_nav:
        rows.append(_watch_nav_row(lang))
    return InlineKeyboardMarkup(rows)


def watch_lang_keyboard(lang: str, *, show_nav: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(t("watch_lang_any", lang), callback_data="watch_lang:any")],
        [
            InlineKeyboardButton(t("watch_lang_ru", lang), callback_data="watch_lang:ru"),
            InlineKeyboardButton(t("watch_lang_en", lang), callback_data="watch_lang:en"),
        ],
        [InlineKeyboardButton(t("watch_lang_other", lang), callback_data="watch_lang:other")],
    ]
    if show_nav:
        rows.append(_watch_nav_row(lang))
    return InlineKeyboardMarkup(rows)


def watch_mature_keyboard(lang: str, *, show_nav: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t("watch_mature_exclude", lang), callback_data="watch_mature:1"
            )
        ],
        [
            InlineKeyboardButton(
                t("watch_mature_allow", lang), callback_data="watch_mature:0"
            )
        ],
    ]
    if show_nav:
        rows.append(_watch_nav_row(lang))
    return InlineKeyboardMarkup(rows)


def watch_tags_keyboard(lang: str, *, show_nav: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(t("watch_tags_skip", lang), callback_data="watch_tags:skip")],
    ]
    if show_nav:
        rows.append(_watch_nav_row(lang))
    return InlineKeyboardMarkup(rows)


def watch_mode_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("watch_mode_search", lang),
                    callback_data="watch_mode:search",
                )
            ],
            [
                InlineKeyboardButton(
                    t("watch_mode_alert", lang),
                    callback_data="watch_mode:alert",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang),
                    callback_data="watch_nav:cancel",
                )
            ],
        ]
    )


def watch_delivery_keyboard(
    lang: str, *, show_nav: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t("watch_delivery_realtime", lang),
                callback_data="watch_delivery:realtime",
            )
        ],
        [
            InlineKeyboardButton(
                t("watch_delivery_digest", lang),
                callback_data="watch_delivery:digest",
            )
        ],
    ]
    if show_nav:
        rows.append(_watch_nav_row(lang))
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang),
                    callback_data="watch_delivery:cancel",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def category_watch_digest_more_keyboard(lang: str, offset: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("category_watch_digest_more", lang),
                    callback_data=f"cw_digest:more:{int(offset)}",
                )
            ]
        ]
    )


def watch_suggest_keyboard(
    lang: str, *, offer_create_alerts: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if offer_create_alerts:
        rows.append(
            [
                InlineKeyboardButton(
                    t("watch_create_alerts", lang),
                    callback_data="watch:create_alerts",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(t("watch_again", lang), callback_data="watch:again")]
    )
    return InlineKeyboardMarkup(rows)


def dest_keyboard(
    lang: str,
    *,
    early: bool = False,
    show_continue: bool = False,
    allow_skip: bool = True,
    allow_vk: bool = True,
    back_callback: str | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(t("dest_dm", lang), callback_data="dest:dm")],
        [
            InlineKeyboardButton(
                t("dest_channel", lang), callback_data="dest:channel"
            )
        ],
        [
            InlineKeyboardButton(
                t("dest_group", lang), callback_data="dest:group"
            )
        ],
        [
            InlineKeyboardButton(
                t("dest_discord", lang), callback_data="dest:discord"
            )
        ],
        [
            InlineKeyboardButton(
                t("dest_max", lang), callback_data="dest:max"
            )
        ],
    ]
    # VK wall autoposting is hidden for the Ukrainian locale (VK is blocked
    # in Ukraine) and for non-live alert types.
    if allow_vk and lang != "uk":
        rows.append(
            [
                InlineKeyboardButton(
                    t("dest_vk", lang), callback_data="dest:vk"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("dest_webhook", lang), callback_data="dest:webhook"
            )
        ]
    )
    if early:
        if allow_skip:
            rows.append(
                [InlineKeyboardButton(t("dest_skip", lang), callback_data="dest:skip")]
            )
    else:
        if show_continue:
            rows.append(
                [
                    InlineKeyboardButton(
                        t("dest_continue", lang), callback_data="dest:continue"
                    )
                ]
            )
    if back_callback:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_back", lang), callback_data=back_callback
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def dest_add_bot_url(*, bot_username: str, for_channel: bool) -> str:
    """Inline-safe deep link to add the bot with needed admin rights."""
    bot = (bot_username or "").strip().lstrip("@")
    if for_channel:
        # startchannel requires admin=; post + delete cover alert delivery.
        return (
            f"https://t.me/{bot}?startchannel&admin="
            "post_messages+delete_messages+pin_messages+manage_chat"
        )
    # Payload ``bind`` is handled by try_handle_group_dest_bind_start / private
    # /start bind resume when the bot is already a member.
    return (
        f"https://t.me/{bot}?startgroup=bind&admin="
        "delete_messages+pin_messages+manage_topics+manage_chat"
    )


def dest_bind_keyboard(
    lang: str,
    *,
    for_channel: bool,
    bot_username: str,
    back: bool = False,
) -> InlineKeyboardMarkup:
    """Inline pick-existing + Add-bot URL + Cancel; Back on final (Android-safe)."""
    pick_label = t(
        "dest_pick_existing_channel" if for_channel else "dest_pick_existing_group",
        lang,
    )
    add_label = t(
        "dest_request_channel" if for_channel else "dest_request_group", lang
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(pick_label, callback_data="dest_req:pick")],
        [
            InlineKeyboardButton(
                add_label,
                url=dest_add_bot_url(
                    bot_username=bot_username, for_channel=for_channel
                ),
            )
        ],
    ]
    nav: list[InlineKeyboardButton] = []
    if back:
        nav.append(
            InlineKeyboardButton(
                btn("wizard_back", lang), callback_data="wizard_nav:back"
            )
        )
    nav.append(
        InlineKeyboardButton(
            btn("wizard_cancel", lang), callback_data="wizard_nav:cancel"
        )
    )
    rows.append(nav)
    return InlineKeyboardMarkup(rows)


def draft_resume_keyboard(lang: str, sub_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("draft_resume_edit", lang),
                    callback_data=f"draft_resume:edit:{sub_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("draft_resume_continue", lang),
                    callback_data="draft_resume:continue",
                )
            ],
        ]
    )


def wizard_draft_remind_keyboard(lang: str) -> InlineKeyboardMarkup:
    """Cold DM after unfinished create-wizard; opens New → draft resume."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("btn_wizard_draft_remind", lang),
                    callback_data="wizard_draft_remind:go",
                )
            ],
            [dm_main_menu_button(lang)],
        ]
    )


def dest_streamer_topic_keyboard(
    lang: str,
    *,
    enabled: bool,
    icon_emoji: str = "",
) -> InlineKeyboardMarkup:
    """Premium advanced_mode: per-streamer DM topic toggle after dest:dm."""
    mark = "✅ " if enabled else "⬜️ "
    icon_label = (
        t("dest_streamer_topic_icon", lang, emoji=icon_emoji)
        if icon_emoji
        else t("dest_streamer_topic_icon_none", lang)
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                mark + t("dest_streamer_topic_toggle", lang),
                callback_data="dest_topic:toggle",
            )
        ],
    ]
    if enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    f"🎨 {icon_label}",
                    callback_data="dest_topic:icon",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("dest_streamer_topic_back", lang),
                callback_data="dest_topic:back",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("dest_streamer_topic_done", lang),
                callback_data="dest_topic:done",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def dest_streamer_topic_icon_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("dest_streamer_topic_icon_skip", lang),
                    callback_data="dest_topic:icon_skip",
                )
            ]
        ]
    )


def dest_streamer_topic_delete_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("dest_streamer_topic_delete_yes", lang),
                    callback_data="dest_topic:delete_yes",
                )
            ],
            [
                InlineKeyboardButton(
                    t("dest_streamer_topic_delete_no", lang),
                    callback_data="dest_topic:delete_no",
                )
            ],
        ]
    )


def category_filter_nav_keyboard(
    lang: str, *, has_cats: bool, show_done: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_cats:
        rows.append(
            [
                InlineKeyboardButton(
                    t("category_filter_clear", lang), callback_data="catfilt:clear"
                )
            ]
        )
    if show_done:
        rows.append(
            [
                InlineKeyboardButton(
                    t("category_filter_done", lang), callback_data="catfilt:done"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(btn("wizard_back", lang), callback_data="catfilt:back"),
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="catfilt:cancel"
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def category_filter_pick_keyboard(
    lang: str,
    cats: list[dict[str, str]],
    *,
    companies: dict[str, str] | None = None,
    page: int = 0,
    page_size: int = 5,
) -> InlineKeyboardMarkup:
    from collections import Counter

    usable = [
        (i, c)
        for i, c in enumerate(cats)
        if str(c.get("id") or "").strip() and str(c.get("name") or "").strip()
    ]
    size = max(1, int(page_size))
    total_pages = max(1, (len(usable) + size - 1) // size) if usable else 1
    page = max(0, min(int(page), total_pages - 1))
    chunk = usable[page * size : (page + 1) * size]
    # Counts over the full hit list so duplicates stay labeled across pages.
    name_counts = Counter(
        str(c.get("name") or "").strip().casefold() for _, c in usable
    )
    rows: list[list[InlineKeyboardButton]] = []
    for i, c in chunk:
        name = str(c.get("name") or "?").strip() or "?"
        label = name
        if name_counts[name.casefold()] > 1:
            company = (companies or {}).get(str(c.get("id") or ""))
            if company:
                label = f"{name} ({company})"
        rows.append(
            [
                InlineKeyboardButton(
                    label[:64],
                    callback_data=f"catfilt:pick:{i}",
                )
            ]
        )
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton("‹", callback_data=f"catfilt:page:{page - 1}")
            )
        nav.append(
            InlineKeyboardButton(
                f"{page + 1}/{total_pages}", callback_data="catfilt:page:noop"
            )
        )
        if page < total_pages - 1:
            nav.append(
                InlineKeyboardButton("›", callback_data=f"catfilt:page:{page + 1}")
            )
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_back", lang), callback_data="catfilt:back"
            ),
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="catfilt:cancel"
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def advanced_options_keyboard(
    lang: str,
    *,
    want_image: bool,
    want_strip: bool,
    want_ignore: bool,
    want_delay: bool,
    want_end_edit: bool = False,
    want_repeat: bool,
    want_delete: bool,
    want_chat: bool,
    want_preview: bool = False,
    want_buttons: bool = False,
    want_pin: bool = False,
    want_live_remind: bool = False,
    want_schedule_cancel: bool = False,
    want_schedule_block_repeats: bool = False,
    want_multistream: bool = False,
    want_collab: bool = False,
    want_top_donations: bool = False,
    want_categories: bool = False,
    want_repeats: bool = False,
    want_overlap: bool = False,
    want_streamer_topic: bool = False,
    want_silent: bool = False,
    want_apply_defaults: bool = False,
    button_style: str = "",
    show_strip: bool = True,
    show_ignore: bool = True,
    show_chat: bool = True,
    show_delay: bool = True,
    show_end_edit: bool = False,
    show_repeat: bool = True,
    show_repeats: bool = False,
    show_overlap: bool = False,
    show_preview: bool = False,
    show_buttons: bool = False,
    show_live_remind: bool = False,
    show_schedule_remind: bool = False,
    show_schedule_block_repeats: bool = False,
    show_schedule_cancel: bool = False,
    show_multistream: bool = False,
    show_collab: bool = False,
    show_top_donations: bool = False,
    show_categories: bool = False,
    show_streamer_topic: bool = False,
    show_silent: bool = False,
    show_apply_defaults: bool = True,
    advanced_expanded: bool = False,
    locked: frozenset[str] | set[str] | None = None,
) -> InlineKeyboardMarkup:
    from alert_settings import (
        ADVOPT_ADVANCED_IDS,
        ADVOPT_LABEL_KEY,
        ADVOPT_MAIN_IDS,
        ALERT_SETTING_ORDER,
    )
    from stream_alert_defaults import LOCKED_ADVOPT_TOGGLES

    locked = frozenset(locked or ())
    settings_locked = bool(want_apply_defaults)
    want = {
        "image": want_image,
        "strip": want_strip,
        "ignore": want_ignore,
        "categories": want_categories,
        "delay": want_delay,
        "end_edit": want_end_edit,
        "repeat": want_repeat,
        "repeats": want_repeats,
        "overlap": want_overlap,
        "delete": want_delete,
        "pin": want_pin,
        "buttons": want_buttons,
        "chat": want_chat,
        "live_remind": want_live_remind,
        "top_donations": want_top_donations,
        "preview": want_preview,
        "schedule_remind": False,
        "schedule_block_repeats": want_schedule_block_repeats,
        "schedule_cancel": want_schedule_cancel,
        "multistream": want_multistream,
        "collab": want_collab,
        "streamer_topic": want_streamer_topic,
    }
    show = {
        "strip": show_strip,
        "ignore": show_ignore,
        "chat": show_chat,
        "categories": show_categories,
        "delay": show_delay,
        "end_edit": show_end_edit,
        "repeat": show_repeat,
        "repeats": show_repeats,
        "overlap": show_overlap,
        "buttons": show_buttons,
        "live_remind": show_live_remind,
        "top_donations": show_top_donations,
        "preview": show_preview,
        "schedule_remind": show_schedule_remind,
        "schedule_block_repeats": show_schedule_block_repeats,
        "schedule_cancel": show_schedule_cancel,
        "multistream": show_multistream,
        "collab": show_collab,
        "streamer_topic": show_streamer_topic,
    }

    def _row(flag: bool, label_key: str, toggle: str) -> list[InlineKeyboardButton]:
        mark = "✅ " if flag else "⬜️ "
        label = t(label_key, lang)
        if toggle in locked and not flag:
            label = f"🔒 {label}"
        text = mark + label
        # Defaults lock: DisabledButton (no tap). Premium 🔒 stays clickable → upsell.
        if settings_locked and toggle in LOCKED_ADVOPT_TOGGLES:
            return [disabled_inline_button(text)]
        return [
            InlineKeyboardButton(
                text,
                callback_data=f"advopt:toggle:{toggle}",
            )
        ]

    def _visible(sid: str) -> bool:
        if sid in show and not show[sid]:
            return False
        return True

    rows: list[list[InlineKeyboardButton]] = []
    for sid in ALERT_SETTING_ORDER:
        if sid not in ADVOPT_MAIN_IDS or not _visible(sid):
            continue
        rows.append(_row(want[sid], ADVOPT_LABEL_KEY[sid], sid))
    if show_silent:
        rows.append(_row(want_silent, "advanced_options_silent", "silent"))

    # Any advanced row that would show → section toggle (collapse by default).
    advanced_ids = [
        sid
        for sid in ALERT_SETTING_ORDER
        if sid in ADVOPT_ADVANCED_IDS and _visible(sid)
    ]
    if show_streamer_topic:
        advanced_ids.append("streamer_topic")
    if advanced_ids:
        mark = "▼ " if advanced_expanded else "▶ "
        rows.append(
            [
                InlineKeyboardButton(
                    mark + t("advanced_options_section_advanced_btn", lang),
                    callback_data="advopt:section:advanced",
                )
            ]
        )
        if advanced_expanded:
            for sid in advanced_ids:
                if sid == "streamer_topic":
                    rows.append(
                        _row(
                            want_streamer_topic,
                            "advanced_options_streamer_topic",
                            "streamer_topic",
                        )
                    )
                else:
                    rows.append(_row(want[sid], ADVOPT_LABEL_KEY[sid], sid))

    if show_apply_defaults:
        apply_mark = "✅ " if want_apply_defaults else "⬜️ "
        rows.append(
            [
                InlineKeyboardButton(
                    apply_mark + t("edit_apply_defaults", lang),
                    callback_data="advopt:toggle:apply_defaults",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("advanced_options_next", lang),
                callback_data="advopt:next",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def multistream_keyboard(
    lang: str,
    *,
    has_channels: bool = False,
    show_skip: bool = True,
    show_back: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(t("multistream_done", lang), callback_data="ms:done")],
    ]
    if has_channels:
        rows.append(
            [
                InlineKeyboardButton(
                    t("multistream_clear", lang), callback_data="ms:clear"
                )
            ]
        )
    if show_skip:
        rows.append(
            [InlineKeyboardButton(t("multistream_skip", lang), callback_data="ms:skip")]
        )
    if show_back:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_back", lang), callback_data="ms:back"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def custom_buttons_keyboard(
    lang: str,
    buttons: list[dict[str, str]],
    *,
    awaiting_input: bool = False,
    show_skip: bool = False,
    show_back: bool = True,
    show_cancel: bool = True,
) -> InlineKeyboardMarkup:
    from custom_buttons import CUSTOM_BUTTONS_MAX

    rows: list[list[InlineKeyboardButton]] = []
    if awaiting_input:
        rows.append(
            [
                InlineKeyboardButton(
                    t("custom_buttons_back_list", lang),
                    callback_data="cbtn:list",
                )
            ]
        )
    else:
        for i, item in enumerate(buttons):
            label = str(item.get("text") or "")[:40]
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{t('custom_buttons_edit', lang)} {i + 1}. {label}",
                        callback_data=f"cbtn:edit:{i}",
                    ),
                    InlineKeyboardButton(
                        t("custom_buttons_delete", lang),
                        callback_data=f"cbtn:del:{i}",
                    ),
                ]
            )
        if len(buttons) < CUSTOM_BUTTONS_MAX:
            rows.append(
                [
                    InlineKeyboardButton(
                        t("custom_buttons_add", lang),
                        callback_data="cbtn:add",
                    )
                ]
            )
        done_label = (
            t("custom_buttons_skip", lang)
            if show_skip and not buttons
            else t("custom_buttons_done", lang)
        )
        rows.append(
            [InlineKeyboardButton(done_label, callback_data="cbtn:done")]
        )
    if show_back:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_back", lang),
                    callback_data="cbtn:back",
                )
            ]
        )
    if show_cancel:
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang),
                    callback_data="cbtn:cancel",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def delete_old_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("delete_old_yes", lang), callback_data="delete_old:1")],
            [InlineKeyboardButton(t("delete_old_no", lang), callback_data="delete_old:0")],
        ]
    )


def delivery_fail_notice_keyboard(sub_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("delivery_fail_edit_btn", lang),
                    callback_data=f"edit:{sub_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    t("delivery_fail_delete_btn", lang),
                    callback_data=f"delivery_fail_del:{sub_id}",
                )
            ],
        ]
    )


def link_preview_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("link_preview_on", lang), callback_data="link_preview:0")],
            [InlineKeyboardButton(t("link_preview_off", lang), callback_data="link_preview:1")],
        ]
    )


def ignore_keywords_keyboard(
    lang: str,
    *,
    as_cancel: bool = False,
    use_global: bool = False,
    show_back: bool = False,
    show_cancel: bool = False,
    show_igdb: bool = False,
    has_igdb: bool = False,
    has_words: bool = False,
) -> InlineKeyboardMarkup:
    mark = "✅ " if use_global else "❌ "
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                mark + t("ignore_keywords_use_global", lang),
                callback_data="ignore_keywords:global_toggle",
            )
        ]
    ]
    if show_igdb:
        rows.append(
            [
                InlineKeyboardButton(
                    t("ignored_words_igdb", lang),
                    callback_data="ignored_words:igdb",
                )
            ]
        )
        if has_igdb:
            rows.append(
                [
                    InlineKeyboardButton(
                        t("ignored_words_igdb_delete", lang),
                        callback_data="ignored_words:igdb_del",
                    )
                ]
            )
    if as_cancel:
        if has_words:
            rows.append(
                [
                    InlineKeyboardButton(
                        t("ignored_words_clear", lang),
                        callback_data="ignore_keywords:clear",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    t("ignore_keywords_cancel", lang),
                    callback_data="ignore_keywords:cancel",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    t("ignore_keywords_skip", lang),
                    callback_data="ignore_keywords:skip",
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if show_back:
        nav.append(
            InlineKeyboardButton(
                btn("wizard_back", lang), callback_data="ignore_keywords:back"
            )
        )
    if show_cancel:
        nav.append(
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="ignore_keywords:cancel"
            )
        )
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


def ignored_words_keyboard(
    lang: str, *, has_words: bool, has_igdb: bool = False, show_igdb: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_words:
        rows.append(
            [
                InlineKeyboardButton(
                    t("ignored_words_clear", lang),
                    callback_data="ignored_words:clear",
                )
            ]
        )
    if show_igdb:
        rows.append(
            [
                InlineKeyboardButton(
                    t("ignored_words_igdb", lang),
                    callback_data="ignored_words:igdb",
                )
            ]
        )
        if has_igdb:
            rows.append(
                [
                    InlineKeyboardButton(
                        t("ignored_words_igdb_delete", lang),
                        callback_data="ignored_words:igdb_del",
                    )
                ]
            )
    rows.append(
        [
            InlineKeyboardButton(
                t("ignored_words_cancel", lang),
                callback_data="ignored_words:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def ignore_igdb_pick_keyboard(
    lang: str, candidates: list[dict]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, c in enumerate(candidates):
        kind = str(c.get("kind") or "")
        kind_label = t(f"ignore_igdb_kind_{kind}", lang)
        name = str(c.get("name") or "?")[:48]
        rows.append(
            [
                InlineKeyboardButton(
                    f"{kind_label}: {name}"[:64],
                    callback_data=f"ignore_igdb:pick:{i}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("ignored_words_cancel", lang),
                callback_data="ignore_igdb:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def ignore_igdb_delete_keyboard(
    lang: str, entries: list[dict], selected: set[int]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, entry in enumerate(entries):
        kind = str(entry.get("kind") or "")
        kind_label = t(f"ignore_igdb_kind_{kind}", lang)
        name = str(entry.get("name") or "?")[:40]
        mark = "✅ " if i in selected else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark}🗑 {kind_label}: {name}"[:64],
                    callback_data=f"ignore_igdb_del:sel:{i}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("ignore_igdb_delete_go", lang, count=len(selected)),
                callback_data="ignore_igdb_del:go",
            )
        ]
    )
    if selected:
        rows.append(
            [
                InlineKeyboardButton(
                    t("ignore_igdb_delete_clear", lang),
                    callback_data="ignore_igdb_del:clear",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("ignored_words_cancel", lang),
                callback_data="ignore_igdb_del:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def whisper_alerts_keyboard(lang: str, *, enabled: bool) -> InlineKeyboardMarkup:
    mark = "✅ " if enabled else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    mark + t("whisper_alerts_enable", lang),
                    callback_data="whisper_alerts:toggle",
                )
            ]
        ]
    )


def follow_monitor_keyboard(
    lang: str,
    *,
    enabled: bool,
    notify_follow: bool = False,
    notify_unfollow: bool = False,
    notify_live: bool = False,
) -> InlineKeyboardMarkup:
    mark = "✅ " if enabled else "⬜️ "
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                mark + t("follow_monitor_enable", lang),
                callback_data="follow_monitor:toggle",
            )
        ]
    ]
    if enabled:
        nl = "✅ " if notify_live else "⬜️ "
        nf = "✅ " if notify_follow else "⬜️ "
        nu = "✅ " if notify_unfollow else "⬜️ "
        rows.append(
            [
                InlineKeyboardButton(
                    nl + t("follow_monitor_notify_live", lang),
                    callback_data="follow_monitor:notify:live",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    nf + t("follow_monitor_notify_follow", lang),
                    callback_data="follow_monitor:notify:follow",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    nu + t("follow_monitor_notify_unfollow", lang),
                    callback_data="follow_monitor:notify:unfollow",
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    t("follow_monitor_btn_list_follow", lang),
                    callback_data="follow_monitor:list:current",
                )
            ],
            [
                InlineKeyboardButton(
                    t("follow_monitor_btn_list_new", lang),
                    callback_data="follow_monitor:list:new",
                )
            ],
            [
                InlineKeyboardButton(
                    t("follow_monitor_btn_list_new_unfollow", lang),
                    callback_data="follow_monitor:list:new_unfollow",
                )
            ],
            [
                InlineKeyboardButton(
                    t("follow_monitor_btn_list_unfollow", lang),
                    callback_data="follow_monitor:list:unfollow",
                )
            ],
            [
                InlineKeyboardButton(
                    t("follow_monitor_btn_search", lang),
                    callback_data="follow_monitor:search",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(rows)


def message_draft_keyboard(lang: str, *, enabled: bool) -> InlineKeyboardMarkup:
    mark = "✅ " if enabled else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    mark + t("message_draft_activate", lang),
                    callback_data="message_draft:toggle",
                )
            ]
        ]
    )


def beta_mode_keyboard(
    lang: str,
    features: list[tuple[str, str, bool, str]],
) -> InlineKeyboardMarkup:
    """features: (id, title, enrolled, bug_url) per row."""
    rows: list[list[InlineKeyboardButton]] = []
    for fid, title, enrolled, bug_url in features:
        mark = "✅ " if enrolled else "⬜️ "
        action = t("beta_mode_leave", lang) if enrolled else t("beta_mode_join", lang)
        rows.append(
            [
                InlineKeyboardButton(
                    mark + action + ": " + title,
                    callback_data=f"beta:toggle:{fid}",
                ),
                InlineKeyboardButton(
                    t("beta_mode_report_bug", lang),
                    url=bug_url,
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


def delay_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("delay_yes", lang), callback_data="delay_send:1")],
            [InlineKeyboardButton(t("delay_no", lang), callback_data="delay_send:0")],
        ]
    )


def repeat_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("repeat_yes", lang), callback_data="repeat:1")],
            [InlineKeyboardButton(t("repeat_no", lang), callback_data="repeat:0")],
        ]
    )


def schedule_reminder_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("schedule_reminder_yes", lang),
                    callback_data="sched_remind:1",
                )
            ],
            [
                InlineKeyboardButton(
                    t("schedule_reminder_no", lang),
                    callback_data="sched_remind:0",
                )
            ],
        ]
    )


def alert_type_keyboard(
    lang: str,
    *,
    show_drops: bool = False,
    show_release: bool = True,
    show_giveaways: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t("alert_type_live", lang),
                callback_data="alert_type:live",
            )
        ],
        [
            InlineKeyboardButton(
                t("alert_type_end", lang),
                callback_data="alert_type:end",
            )
        ],
        [
            InlineKeyboardButton(
                t("alert_type_upcoming", lang),
                callback_data="alert_type:upcoming",
            )
        ],
        [
            InlineKeyboardButton(
                t("alert_type_ai", lang),
                callback_data="alert_type:ai",
            )
        ],
        [
            InlineKeyboardButton(
                t("alert_type_category", lang),
                callback_data="alert_type:category",
            )
        ],
    ]
    if show_drops:
        rows.append(
            [
                InlineKeyboardButton(
                    t("alert_type_drops", lang),
                    callback_data="alert_type:drops",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("alert_type_game", lang),
                callback_data="alert_type:game",
            )
        ]
    )
    if show_release:
        rows.append(
            [
                InlineKeyboardButton(
                    t("alert_type_release", lang),
                    callback_data="alert_type:release",
                )
            ]
        )
    if show_giveaways:
        rows.append(
            [
                InlineKeyboardButton(
                    t("alert_type_giveaways", lang),
                    callback_data="alert_type:giveaways",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("other", lang),
                callback_data="alert_type:other",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang),
                callback_data="alert_type:cancel",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def new_sub_other_keyboard(
    lang: str, *, user_id: int | None = None, db: object | None = None
) -> InlineKeyboardMarkup:
    """Other features from New subscription (§2.1); Back returns to alert type."""
    from chat_webapp import stream_chat_menu_inline_button

    def _btn(key: str) -> InlineKeyboardButton:
        if key == "chat":
            return stream_chat_menu_inline_button(lang, user_id=user_id)
        return InlineKeyboardButton(
            btn(key, lang), callback_data=f"new_sub_other:{key}"
        )

    # Same row layout as other_menu_inline (pairs, then full-width).
    rows = [
        [_btn("ai_clips"), _btn("vod_proxy")],
        [_btn("whisper_alerts"), _btn("create_schedule")],
        [_btn("chat"), _btn("game_info")],
        [_btn("follow_monitor")],
        [_btn("watch")],
        [_btn("channel_stats")],
    ]
    if _audio_watch_visible(db, user_id):
        rows.append([_btn("audio_watch")])
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_back", lang),
                callback_data="new_sub_other:back",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def schedule_live_add_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("schedule_live_add_yes", lang),
                    callback_data="sched_live:1",
                )
            ],
            [
                InlineKeyboardButton(
                    t("schedule_live_add_no", lang),
                    callback_data="sched_live:0",
                )
            ],
        ]
    )


def admin_type_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("broadcast_type_bot_update", lang),
                    callback_data="admin_type:bot_update",
                )
            ],
            [
                InlineKeyboardButton(
                    t("broadcast_type_availability", lang),
                    callback_data="admin_type:availability",
                )
            ],
            [
                InlineKeyboardButton(
                    t("broadcast_type_other", lang),
                    callback_data="admin_type:other",
                )
            ],
            [
                InlineKeyboardButton(
                    t("broadcast_type_promo", lang),
                    callback_data="admin_type:promo",
                )
            ],
            [
                InlineKeyboardButton(
                    t("broadcast_type_max", lang),
                    callback_data="admin_type:max",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="admin_type:cancel"
                )
            ],
        ]
    )


def admin_other_audience_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("broadcast_audience_ids", lang),
                    callback_data="admin_audience:ids",
                )
            ],
            [
                InlineKeyboardButton(
                    t("broadcast_audience_all", lang),
                    callback_data="admin_audience:all",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="admin_audience:cancel"
                )
            ],
        ]
    )


def sys_notifications_keyboard(
    lang: str,
    *,
    updates_enabled: bool,
    availability_enabled: bool,
    other_enabled: bool,
    promo_enabled: bool = True,
    sync_enabled: bool,
    beta_enabled: bool = False,
) -> InlineKeyboardMarkup:
    updates_mark = "✅ " if updates_enabled else "❌ "
    availability_mark = "✅ " if availability_enabled else "❌ "
    other_mark = "✅ " if other_enabled else "❌ "
    promo_mark = "✅ " if promo_enabled else "❌ "
    sync_mark = "✅ " if sync_enabled else "❌ "
    beta_mark = "✅ " if beta_enabled else "❌ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    updates_mark + t("sys_updates_label", lang),
                    callback_data="sys_updates:toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    availability_mark + t("sys_availability_label", lang),
                    callback_data="sys_availability:toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    other_mark + t("sys_other_label", lang),
                    callback_data="sys_other:toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    promo_mark + t("sys_promo_label", lang),
                    callback_data="sys_promo:toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    sync_mark + t("sys_sync_label", lang),
                    callback_data="sys_sync:toggle",
                )
            ],
            [
                InlineKeyboardButton(
                    beta_mark + t("sys_beta_label", lang),
                    callback_data="sys_beta:toggle",
                )
            ],
        ]
    )


def premium_promo_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("premium_promo_enter", lang),
                    callback_data="premium:promo_enter",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_promo_skip", lang),
                    callback_data="premium:promo_skip",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("premium_feat_back", lang),
                    callback_data="premium:promo_cancel",
                )
            ],
        ]
    )


_WEEKDAYS = {
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "ru": ["пн", "вт", "ср", "чт", "пт", "сб", "вс"],
    "uk": ["пн", "вт", "ср", "чт", "пт", "сб", "нд"],
    "it": ["lun", "mar", "mer", "gio", "ven", "sab", "dom"],
    "es": ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"],
}
_MONTHS = {
    "en": ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "ru": ["", "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"],
    "uk": ["", "січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"],
    "it": ["", "gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"],
    "es": ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"],
}
# Nominative short names for month picker buttons (genitive _MONTHS is for date phrases).
_MONTH_BUTTONS = {
    "en": ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "ru": ["", "Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"],
    "uk": ["", "Січ", "Лют", "Бер", "Кві", "Тра", "Чер", "Лип", "Сер", "Вер", "Жов", "Лис", "Гру"],
    "it": ["", "Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic"],
    "es": ["", "Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"],
}
SCHEDULE_CALENDAR_MONTHS = 12
SCHEDULE_MAX_DAY_OFFSET = 366


def _format_schedule_date(d: date, lang: str) -> str:
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    wd = _WEEKDAYS[loc][d.weekday()]
    month = _MONTHS[loc][d.month]
    if loc in ("ru", "uk"):
        return f"{wd}, {d.day} {month}"
    return f"{wd}, {month} {d.day}"


def format_stream_schedule_date(d: date, lang: str) -> str:
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    month = _MONTHS[loc][d.month]
    if loc in ("ru", "uk"):
        return f"{d.day} {month}"
    return f"{d.day} {month}"


def format_stream_schedule_prompt_date(d: date, lang: str) -> str:
    return _format_schedule_date(d, lang)


def format_schedule_slot_label(game: str, description: str = "") -> str:
    """Display label: `Deponia` or `Deponia | Описание`."""
    game_s = (game or "").strip()
    desc_s = (description or "").strip()
    if game_s and desc_s and desc_s != game_s:
        return f"{game_s} | {desc_s}"
    return game_s or desc_s


def format_stream_schedule_result(entries: list[dict], lang: str) -> str:
    lines = [
        t(
            "stream_schedule_line",
            lang,
            date=format_stream_schedule_date(entry["date"], lang),
            time=entry["time"],
            game=format_schedule_slot_label(
                str(entry.get("game") or ""),
                str(entry.get("description") or ""),
            ),
        )
        for entry in entries
    ]
    return "\n".join(lines)


def stream_schedule_confirm_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("stream_schedule_yes", lang), callback_data="stream_sched:confirm:1")],
            [InlineKeyboardButton(t("stream_schedule_no", lang), callback_data="stream_sched:confirm:0")],
            [
                InlineKeyboardButton(
                    t("stream_schedule_mode_tz_btn", lang),
                    callback_data="stream_sched:tz:confirm",
                )
            ],
        ]
    )


def stream_schedule_mode_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("stream_schedule_mode_week_btn", lang),
                    callback_data="stream_sched:mode:week",
                )
            ],
            [
                InlineKeyboardButton(
                    t("stream_schedule_mode_day_btn", lang),
                    callback_data="stream_sched:mode:day",
                )
            ],
            [
                InlineKeyboardButton(
                    t("stream_schedule_mode_vacation_btn", lang),
                    callback_data="stream_sched:mode:vacation",
                )
            ],
            [
                InlineKeyboardButton(
                    t("stream_schedule_mode_skip_today_btn", lang),
                    callback_data="stream_sched:mode:skip_today",
                )
            ],
            [
                InlineKeyboardButton(
                    t("stream_schedule_mode_tz_btn", lang),
                    callback_data="stream_sched:tz:mode",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
                )
            ],
        ]
    )


def stream_schedule_vacation_month_keyboard(lang: str) -> InlineKeyboardMarkup:
    kb = schedule_month_keyboard(lang, prefix="vac")
    rows = [list(row) for row in kb.inline_keyboard]
    rows[-1] = [
        InlineKeyboardButton(
            btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
        )
    ]
    return InlineKeyboardMarkup(rows)


def stream_schedule_vacation_active_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("stream_schedule_vacation_exit_btn", lang),
                    callback_data="stream_sched:vac_manage:exit",
                )
            ],
            [
                InlineKeyboardButton(
                    t("stream_schedule_vacation_fix_btn", lang),
                    callback_data="stream_sched:vac_manage:fix",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
                )
            ],
        ]
    )


def stream_schedule_vacation_auto_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("stream_schedule_vacation_auto_yes", lang),
                    callback_data="stream_sched:vac_auto:1",
                )
            ],
            [
                InlineKeyboardButton(
                    t("stream_schedule_vacation_auto_no", lang),
                    callback_data="stream_sched:vac_auto:0",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
                )
            ],
        ]
    )


def stream_schedule_publish_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("stream_schedule_publish_yes", lang), callback_data="stream_sched:publish:1")],
            [InlineKeyboardButton(t("stream_schedule_publish_no", lang), callback_data="stream_sched:publish:0")],
        ]
    )


def stream_schedule_duration_keyboard(lang: str) -> InlineKeyboardMarkup:
    hour_row = [
        InlineKeyboardButton(
            t("stream_schedule_duration_hour", lang, hours=h),
            callback_data=f"stream_sched:duration:{h}",
        )
        for h in (1, 2, 3, 4)
    ]
    return InlineKeyboardMarkup(
        [
            hour_row,
            [
                InlineKeyboardButton(
                    t("stream_schedule_duration_unsure", lang),
                    callback_data="stream_sched:duration:0",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
                )
            ],
        ]
    )


def template_typo_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("delay_yes", lang), callback_data="template_typo:1")],
            [InlineKeyboardButton(t("delay_no", lang), callback_data="template_typo:0")],
        ]
    )


def template_link_check_keyboard(
    lang: str, *, add_link: bool = False
) -> InlineKeyboardMarkup:
    mark = "✅ " if add_link else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    mark + t("template_link_add_label", lang),
                    callback_data="template_link:add",
                )
            ],
            [
                InlineKeyboardButton(
                    btn("wizard_back", lang), callback_data="template_link:back"
                ),
                InlineKeyboardButton(
                    t("btn_wizard_next", lang), callback_data="template_link:next"
                ),
            ],
        ]
    )


def stored_typo_fix_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("delay_yes", lang), callback_data="stored_typo_fix:1")],
            [InlineKeyboardButton(t("delay_no", lang), callback_data="stored_typo_fix:0")],
        ]
    )



def manual_template_confirm_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    btn("wizard_back", lang), callback_data="manual_tpl:back"
                ),
                InlineKeyboardButton(
                    t("btn_wizard_next", lang), callback_data="manual_tpl:go"
                ),
            ],
        ]
    )


def template_strip_keyboard(
    lang: str,
    *,
    enabled: bool = False,
    show_strip: bool = True,
    show_back: bool = False,
    show_cancel: bool = False,
    manual: bool = False,
    show_manual: bool = True,
    show_stats: bool = False,
    stats: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if show_manual:
        manual_mark = "✅ " if manual else "⬜️ "
        rows.append(
            [
                InlineKeyboardButton(
                    manual_mark + t("manual_template_label", lang),
                    callback_data="manual_tpl:toggle",
                )
            ]
        )
        if show_stats:
            stats_mark = "✅ " if stats else "⬜️ "
            rows.append(
                [
                    InlineKeyboardButton(
                        stats_mark + t("end_stream_stats_label", lang),
                        callback_data="end_stats:toggle",
                    )
                ]
            )
        if manual:
            rows.append(
                [
                    InlineKeyboardButton(
                        t("btn_wizard_next", lang),
                        callback_data="manual_tpl:next",
                    )
                ]
            )
    if show_strip:
        mark = "✅ " if enabled else "❌ "
        rows.append(
            [
                InlineKeyboardButton(
                    mark + t("strip_name_label", lang),
                    callback_data="strip_name:toggle",
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if show_back:
        nav.append(
            InlineKeyboardButton(btn("wizard_back", lang), callback_data="strip_name:back")
        )
    if show_cancel:
        nav.append(
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="strip_name:cancel"
            )
        )
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


def overlap_options_keyboard(
    lang: str,
    *,
    block_overlap: bool = False,
    block_repeat_when_last: bool = False,
) -> InlineKeyboardMarkup:
    """Dedicated overlap-guard screen (create + edit): description + two checkboxes."""
    block_mark = "✅ " if block_overlap else "⬜️ "
    reps_mark = "✅ " if block_repeat_when_last else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    block_mark + t("advanced_options_overlap_block", lang),
                    callback_data="overlap_opt:toggle:block",
                )
            ],
            [
                InlineKeyboardButton(
                    reps_mark + t("advanced_options_overlap_block_repeats", lang),
                    callback_data="overlap_opt:toggle:block_repeats",
                )
            ],
            [
                InlineKeyboardButton(
                    t("overlap_options_next", lang),
                    callback_data="overlap_opt:next",
                )
            ],
        ]
    )


def collab_notify_mode_keyboard(
    lang: str,
    *,
    edit_previous: bool = False,
) -> InlineKeyboardMarkup:
    """After collab template: send new alert vs edit previous live message."""
    send_mark = "✅ " if not edit_previous else "⬜️ "
    edit_mark = "✅ " if edit_previous else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    send_mark + t("collab_notify_mode_send_new", lang),
                    callback_data="collab_notify:toggle:new",
                )
            ],
            [
                InlineKeyboardButton(
                    edit_mark + t("collab_notify_mode_edit_previous", lang),
                    callback_data="collab_notify:toggle:edit",
                )
            ],
            [
                InlineKeyboardButton(
                    t("collab_notify_mode_next", lang),
                    callback_data="collab_notify:next",
                )
            ],
        ]
    )


def image_cover_prompt(
    lang: str,
    *,
    platform_label: str,
    has_image: bool = False,
    allow_stream_preview: bool = True,
    allow_capture_preview: bool = True,
    allow_game_cover: bool = True,
) -> str:
    """Cover-step copy: only options this platform can deliver."""
    bullets: list[str] = []
    if allow_stream_preview:
        bullets.append(t("image_ask_line_preview", lang, platform=platform_label))
    if allow_capture_preview:
        bullets.append(t("image_ask_line_gif", lang))
        bullets.append(t("image_ask_line_video", lang))
    if allow_game_cover:
        bullets.append(t("image_ask_line_game", lang, platform=platform_label))
        bullets.append(t("image_ask_line_ai", lang))
    bullets.append(t("image_ask_line_own", lang))
    if not has_image:
        bullets.append(t("image_ask_line_next", lang))
    title = t("edit_image_prompt" if has_image else "image_ask", lang)
    return title + "\n\n" + "\n".join(bullets)


def image_ask_keyboard(
    lang: str,
    *,
    game_cover_on: bool = False,
    ai_cover_on: bool = False,
    stream_preview_on: bool = False,
    stream_video_preview_on: bool = False,
    stream_file_video_preview_on: bool = False,
    own_only: bool = False,
    allow_stream_preview: bool = False,
    allow_game_cover: bool = False,
) -> InlineKeyboardMarkup:
    if own_only:
        preview_mark = "✅ " if stream_preview_on else "⬜️ "
        cover_mark = "✅ " if game_cover_on else "⬜️ "
        ai_mark = "✅ " if ai_cover_on else "⬜️ "
        rows: list[list[InlineKeyboardButton]] = []
        if allow_stream_preview:
            rows.append(
                [
                    InlineKeyboardButton(
                        preview_mark + t("image_stream_preview", lang),
                        callback_data="image_ask:stream_preview",
                    )
                ]
            )
        if allow_game_cover:
            rows.append(
                [
                    InlineKeyboardButton(
                        cover_mark + t("image_game_cover", lang),
                        callback_data="image_ask:game_cover",
                    )
                ]
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        ai_mark + t("image_ai_cover", lang),
                        callback_data="image_ask:ai_image",
                    )
                ]
            )
        rows.append(
            [InlineKeyboardButton(t("image_add", lang), callback_data="image_ask:add")]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    t("btn_wizard_next", lang), callback_data="image_ask:next"
                )
            ]
        )
        return InlineKeyboardMarkup(rows)
    preview_mark = "✅ " if stream_preview_on else "⬜️ "
    gif_mark = "✅ " if stream_video_preview_on else "⬜️ "
    file_video_mark = "✅ " if stream_file_video_preview_on else "⬜️ "
    cover_mark = "✅ " if game_cover_on else "⬜️ "
    ai_mark = "✅ " if ai_cover_on else "⬜️ "
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    preview_mark + t("image_stream_preview", lang),
                    callback_data="image_ask:stream_preview",
                )
            ],
            [
                InlineKeyboardButton(
                    gif_mark + t("image_stream_video_preview", lang),
                    callback_data="image_ask:stream_video_preview",
                )
            ],
            [
                InlineKeyboardButton(
                    file_video_mark + t("image_stream_file_video_preview", lang),
                    callback_data="image_ask:stream_file_video_preview",
                )
            ],
            [
                InlineKeyboardButton(
                    cover_mark + t("image_game_cover", lang),
                    callback_data="image_ask:game_cover",
                )
            ],
            [
                InlineKeyboardButton(
                    ai_mark + t("image_ai_cover", lang),
                    callback_data="image_ask:ai_image",
                )
            ],
            [InlineKeyboardButton(t("image_add", lang), callback_data="image_ask:add")],
            [InlineKeyboardButton(t("btn_wizard_next", lang), callback_data="image_ask:next")],
        ]
    )


def image_edit_keyboard(
    lang: str,
    *,
    has_image: bool,
    game_cover_on: bool = False,
    ai_cover_on: bool = False,
    stream_preview_on: bool = False,
    stream_video_preview_on: bool = False,
    stream_file_video_preview_on: bool = False,
    own_only: bool = False,
    allow_stream_preview: bool = False,
    allow_game_cover: bool = False,
) -> InlineKeyboardMarkup:
    if own_only and not allow_stream_preview and not allow_game_cover:
        if has_image:
            return InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            t("edit_image_replace", lang),
                            callback_data="image_ask:add",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            t("edit_image_delete", lang),
                            callback_data="image_ask:delete",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            t("edit_image_keep", lang),
                            callback_data="image_ask:keep",
                        )
                    ],
                ]
            )
        return image_ask_keyboard(lang, own_only=True)
    if own_only:
        preview_mark = "✅ " if stream_preview_on else "⬜️ "
        cover_mark = "✅ " if game_cover_on else "⬜️ "
        ai_mark = "✅ " if ai_cover_on else "⬜️ "
        rows: list[list[InlineKeyboardButton]] = []
        if allow_stream_preview:
            rows.append(
                [
                    InlineKeyboardButton(
                        preview_mark + t("image_stream_preview", lang),
                        callback_data="image_ask:stream_preview",
                    )
                ]
            )
        if allow_game_cover:
            rows.append(
                [
                    InlineKeyboardButton(
                        cover_mark + t("image_game_cover", lang),
                        callback_data="image_ask:game_cover",
                    )
                ]
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        ai_mark + t("image_ai_cover", lang),
                        callback_data="image_ask:ai_image",
                    )
                ]
            )
        if has_image:
            rows.extend(
                [
                    [
                        InlineKeyboardButton(
                            t("edit_image_replace", lang),
                            callback_data="image_ask:add",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            t("edit_image_delete", lang),
                            callback_data="image_ask:delete",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            t("edit_image_keep", lang),
                            callback_data="image_ask:keep",
                        )
                    ],
                ]
            )
            return InlineKeyboardMarkup(rows)
        return image_ask_keyboard(
            lang,
            game_cover_on=game_cover_on,
            ai_cover_on=ai_cover_on,
            stream_preview_on=stream_preview_on,
            own_only=True,
            allow_stream_preview=allow_stream_preview,
            allow_game_cover=allow_game_cover,
        )
    preview_mark = "✅ " if stream_preview_on else "⬜️ "
    gif_mark = "✅ " if stream_video_preview_on else "⬜️ "
    file_video_mark = "✅ " if stream_file_video_preview_on else "⬜️ "
    cover_mark = "✅ " if game_cover_on else "⬜️ "
    ai_mark = "✅ " if ai_cover_on else "⬜️ "
    preview_row = [
        InlineKeyboardButton(
            preview_mark + t("image_stream_preview", lang),
            callback_data="image_ask:stream_preview",
        )
    ]
    gif_row = [
        InlineKeyboardButton(
            gif_mark + t("image_stream_video_preview", lang),
            callback_data="image_ask:stream_video_preview",
        )
    ]
    file_video_row = [
        InlineKeyboardButton(
            file_video_mark + t("image_stream_file_video_preview", lang),
            callback_data="image_ask:stream_file_video_preview",
        )
    ]
    cover_row = [
        InlineKeyboardButton(
            cover_mark + t("image_game_cover", lang),
            callback_data="image_ask:game_cover",
        )
    ]
    ai_row = [
        InlineKeyboardButton(
            ai_mark + t("image_ai_cover", lang),
            callback_data="image_ask:ai_image",
        )
    ]
    if has_image:
        return InlineKeyboardMarkup(
            [
                preview_row,
                gif_row,
                file_video_row,
                cover_row,
                ai_row,
                [
                    InlineKeyboardButton(
                        t("edit_image_replace", lang),
                        callback_data="image_ask:add",
                    )
                ],
                [
                    InlineKeyboardButton(
                        t("edit_image_delete", lang),
                        callback_data="image_ask:delete",
                    )
                ],
                [
                    InlineKeyboardButton(
                        t("edit_image_keep", lang),
                        callback_data="image_ask:keep",
                    )
                ],
            ]
        )
    return image_ask_keyboard(
        lang,
        game_cover_on=game_cover_on,
        ai_cover_on=ai_cover_on,
        stream_preview_on=stream_preview_on,
        stream_video_preview_on=stream_video_preview_on,
        stream_file_video_preview_on=stream_file_video_preview_on,
    )


def image_position_keyboard(
    lang: str, *, allow_before: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if allow_before:
        rows.append(
            [
                InlineKeyboardButton(
                    t("image_position_before", lang),
                    callback_data="image_pos:before",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("image_position_after", lang),
                callback_data="image_pos:after",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_back", lang), callback_data="wizard_nav:back"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def stream_schedule_day_keyboard(
    lang: str, *, show_finish: bool, show_skip: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if show_skip:
        rows.append(
            [
                InlineKeyboardButton(
                    t("stream_schedule_no_stream", lang),
                    callback_data="stream_sched:skip",
                )
            ]
        )
    if show_finish:
        rows.append(
            [
                InlineKeyboardButton(
                    t("stream_schedule_finish", lang),
                    callback_data="stream_sched:finish",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def stream_schedule_occupied_keyboard(
    lang: str, slots: list[dict]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, slot in enumerate(slots):
        if not slot.get("id"):
            continue
        label = f"{slot.get('time', '')} {slot.get('game', '')}".strip()
        if len(label) > 48:
            label = label[:45] + "…"
        rows.append(
            [
                InlineKeyboardButton(label or "—", callback_data="stream_sched:noop"),
                InlineKeyboardButton(
                    t("stream_schedule_edit_slot", lang),
                    callback_data=f"stream_sched:edit:{i}",
                ),
                InlineKeyboardButton(
                    t("stream_schedule_delete_slot", lang),
                    callback_data=f"stream_sched:delete:{i}",
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t("stream_schedule_add_slot", lang),
                callback_data="stream_sched:add",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("stream_schedule_slots_done", lang),
                callback_data="stream_sched:slots_done",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def stream_schedule_fix_day_keyboard(
    lang: str, dates: list[date]
) -> InlineKeyboardMarkup:
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    rows: list[list[InlineKeyboardButton]] = []
    for i, d in enumerate(dates):
        # Short day buttons; the full date is shown in the next prompt.
        day_short = _WEEKDAYS[loc][d.weekday()].upper()
        rows.append(
            [InlineKeyboardButton(day_short, callback_data=f"stream_sched:fix_day:{i}")]
        )
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_cancel", lang), callback_data="stream_sched:cancel"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def format_schedule_month_label(year: int, month: int, lang: str) -> str:
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    label = _MONTH_BUTTONS[loc][month]
    now_year = datetime.now(SCHEDULE_TZ).year
    if year != now_year:
        return f"{label} {year}"
    return label


def schedule_month_keyboard(lang: str, *, prefix: str = "sched") -> InlineKeyboardMarkup:
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    now = datetime.now(SCHEDULE_TZ).date()
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    year, month = now.year, now.month
    for _ in range(SCHEDULE_CALENDAR_MONTHS):
        label = format_schedule_month_label(year, month, loc)
        row.append(
            InlineKeyboardButton(
                label, callback_data=f"{prefix}:month:{year}-{month:02d}"
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
        month += 1
        if month > 12:
            month = 1
            year += 1
    if row:
        rows.append(row)
    rows.append(
        [InlineKeyboardButton(btn("wizard_back", lang), callback_data=f"{prefix}:time")]
    )
    return InlineKeyboardMarkup(rows)


def schedule_calendar_days_keyboard(
    lang: str,
    year: int,
    month: int,
    schedule: dict,
    *,
    prefix: str = "sched",
) -> InlineKeyboardMarkup:
    loc = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    now = datetime.now(SCHEDULE_TZ).date()
    selected_offset = int(schedule.get("date_offset", 0))
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(wd, callback_data=f"{prefix}:noop")
            for wd in _WEEKDAYS[loc]
        ]
    ]
    week: list[InlineKeyboardButton] = []
    for d in cal_mod.Calendar(firstweekday=0).itermonthdates(year, month):
        if d.month != month:
            week.append(InlineKeyboardButton("·", callback_data=f"{prefix}:noop"))
        else:
            offset = (d - now).days
            if offset < 0 or offset > SCHEDULE_MAX_DAY_OFFSET:
                week.append(
                    InlineKeyboardButton(str(d.day), callback_data=f"{prefix}:noop")
                )
            else:
                label = f"✅{d.day}" if offset == selected_offset else str(d.day)
                week.append(
                    InlineKeyboardButton(
                        label, callback_data=f"{prefix}:date:{offset}"
                    )
                )
        if len(week) == 7:
            rows.append(week)
            week = []
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_back", lang), callback_data=f"{prefix}:calendar"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def schedule_keyboard(
    lang: str,
    schedule: dict,
    *,
    prefix: str = "sched",
    show_send_now: bool = True,
    show_pin: bool = False,
    pin_message: bool = False,
) -> InlineKeyboardMarkup:
    now = datetime.now(SCHEDULE_TZ)
    page = int(schedule.get("date_page", 0))
    selected_offset = int(schedule.get("date_offset", 0))
    hour = schedule.get("hour")
    minute = schedule.get("minute")
    show_minutes = bool(schedule.get("show_minutes"))
    rows: list[list[InlineKeyboardButton]] = []

    rows.append(
        [
            InlineKeyboardButton(
                t("schedule_show_calendar", lang),
                callback_data=f"{prefix}:calendar",
            )
        ]
    )

    date_row: list[InlineKeyboardButton] = []
    for i in range(3):
        offset = page * 3 + i
        d = now.date() + timedelta(days=offset)
        label = _format_schedule_date(d, lang)
        if offset == selected_offset:
            label = f"✅ {label}"
        date_row.append(
            InlineKeyboardButton(label, callback_data=f"{prefix}:date:{offset}")
        )
    max_page = SCHEDULE_MAX_DAY_OFFSET // 3
    if page < max_page:
        date_row.append(InlineKeyboardButton("→", callback_data=f"{prefix}:date_next"))
    rows.append(date_row)

    rows.append([InlineKeyboardButton(t("schedule_saved_time", lang), callback_data=f"{prefix}:saved")])

    rows.append([InlineKeyboardButton(t("schedule_pick_hour", lang), callback_data=f"{prefix}:noop")])
    for block in range(4):
        hour_row = []
        for h in range(block * 6, block * 6 + 6):
            label = f"{h:02d}"
            if hour == h:
                label = f"✅ {label}"
            hour_row.append(InlineKeyboardButton(label, callback_data=f"{prefix}:hour:{h}"))
        rows.append(hour_row)

    if show_minutes:
        rows.append([InlineKeyboardButton(t("schedule_minutes_header", lang), callback_data=f"{prefix}:noop")])
        min_row: list[InlineKeyboardButton] = []
        for m in range(0, 60, 5):
            label = f"{m:02d}"
            if minute == m:
                label = f"✅ {label}"
            min_row.append(InlineKeyboardButton(label, callback_data=f"{prefix}:min:{m}"))
            if len(min_row) == 6:
                rows.append(min_row)
                min_row = []
        if min_row:
            rows.append(min_row)
    else:
        rows.append([InlineKeyboardButton(t("schedule_pick_minutes", lang), callback_data=f"{prefix}:toggle_min")])

    if show_pin:
        pin_mark = "✅ " if pin_message else "⬜️ "
        rows.append(
            [
                InlineKeyboardButton(
                    pin_mark + t("broadcast_pin", lang),
                    callback_data=f"{prefix}:pin",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(t("schedule_apply", lang), callback_data=f"{prefix}:apply")]
    )
    if show_send_now:
        rows.append([InlineKeyboardButton(t("broadcast_send_now", lang), callback_data=f"{prefix}:now")])
    return InlineKeyboardMarkup(rows)


def scheduled_edit_keyboard(broadcast_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("scheduled_edit_text", lang),
                    callback_data=f"sb_edit_f:{broadcast_id}:text",
                )
            ],
            [
                InlineKeyboardButton(
                    t("scheduled_edit_time", lang),
                    callback_data=f"sb_edit_f:{broadcast_id}:time",
                )
            ],
            [
                InlineKeyboardButton(
                    t("scheduled_delete_btn", lang, id=broadcast_id),
                    callback_data=f"sb_delete:{broadcast_id}",
                )
            ],
        ]
    )


def scheduled_list_keyboard(items: list[int], lang: str) -> InlineKeyboardMarkup | None:
    if not items:
        return None
    rows: list[list[InlineKeyboardButton]] = []
    for broadcast_id in items:
        rows.append(
            [
                InlineKeyboardButton(
                    t("scheduled_edit_btn", lang, id=broadcast_id),
                    callback_data=f"sb_edit:{broadcast_id}",
                ),
                InlineKeyboardButton(
                    t("scheduled_delete_btn", lang, id=broadcast_id),
                    callback_data=f"sb_delete:{broadcast_id}",
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


def edit_game_options_keyboard(
    sub_id: int,
    lang: str,
    *,
    tags_label: str,
    viewers_label: str,
    language_label: str,
    exclude_mature: bool,
    delivery_digest: bool = False,
) -> InlineKeyboardMarkup:
    """Game-alert editor: filter fields + cooldown + delivery. Mature is an in-place checkbox."""
    mature_mark = "✅ " if exclude_mature else "⬜️ "
    delivery_label = t(
        "watch_delivery_label_digest" if delivery_digest else "watch_delivery_label_realtime",
        lang,
    )

    def _btn(label: str, field: str) -> list[InlineKeyboardButton]:
        return [
            InlineKeyboardButton(
                label[:64],
                callback_data=f"edit_g:{sub_id}:{field}",
            )
        ]

    return InlineKeyboardMarkup(
        [
            _btn(f"{t('watch_filt_tags', lang)}: {tags_label}", "tags"),
            _btn(f"{t('watch_filt_viewers', lang)}: {viewers_label}", "viewers"),
            _btn(f"{t('watch_filt_language', lang)}: {language_label}", "language"),
            _btn(mature_mark + t("watch_filt_mature", lang), "mature"),
            _btn(delivery_label, "delivery"),
            _btn(t("edit_game_cooldown", lang), "cooldown"),
        ]
    )


def edit_options_keyboard(
    sub_id: int,
    lang: str,
    *,
    dest_type: str = "dm",
    delete_previous: bool = False,
    pin_message: bool = False,
    has_image: bool = False,
    strip_name_mentions: bool = False,
    attach_chat_button: bool = False,
    attach_live_remind_button: bool = False,
    top_donations: bool = False,
    disable_link_preview: bool = False,
    schedule_reminder_minutes: int = 0,
    show_link_preview: bool = True,
    schedule_reminder_configured: bool = False,
    schedule_reminder_block_repeats: bool = False,
    notify_on_category_change: bool = False,
    notify_on_end: bool = False,
    end_edit_live_alert: bool = False,
    is_upcoming: bool = False,
    show_advanced: bool = True,
    show_custom_buttons: bool = False,
    show_chat: bool = True,
    show_categories: bool = True,
    show_live_remind: bool = False,
    notify_on_schedule_cancel: bool = False,
    show_schedule_cancel: bool = False,
    show_multistream: bool = False,
    show_collab: bool = False,
    notify_on_collab: bool = False,
    show_top_donations: bool = False,
    show_repeats_overlap: bool = False,
    block_overlap: bool = False,
    block_repeat_when_last: bool = False,
    button_style: str = "",
    custom_buttons_count: int = 0,
    multistream_count: int = 0,
    use_stream_defaults: bool = False,
    for_defaults_editor: bool = False,
    show_apply_defaults: bool = True,
    show_test_alert: bool = False,
    section: str | None = None,
    edit_values: dict[str, str] | None = None,
) -> InlineKeyboardMarkup:
    # Shared block order: alert_settings.ALERT_SETTING_ORDER. Edit-only around it:
    # template, image_del, schedule, dest, type/copy.
    from alert_settings import ADVOPT_LABEL_KEY, ALERT_SETTING_ORDER, EDIT_FIELD

    prefix = "defedit" if for_defaults_editor else "edit_f"
    locked = bool(use_stream_defaults) and not for_defaults_editor
    _unlocked_fields = frozenset(
        (
            "apply_defaults",
            "dest",
            "change_type",
            "copy",
            "copy_change",
            "test_alert",
        )
    )

    built: list[tuple[str, InlineKeyboardButton]] = []

    def _btn(text: str, field: str) -> InlineKeyboardButton:
        # Defaults applied: DisabledButton instead of tap → alert.
        if locked and field not in _unlocked_fields:
            button = disabled_inline_button(text)
        else:
            button = InlineKeyboardButton(
                text, callback_data=f"{prefix}:{sub_id}:{field}"
            )
        built.append((field, button))
        return button

    def _plain(text: str, field: str, callback: str) -> InlineKeyboardButton:
        button = InlineKeyboardButton(text, callback_data=callback)
        built.append((field, button))
        return button

    rows: list[list[InlineKeyboardButton]] = [
        [_btn(t("edit_template", lang), "template")],
    ]
    for sid in ALERT_SETTING_ORDER:
        field = EDIT_FIELD[sid]
        if sid == "image":
            rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            if has_image:
                rows.append([_btn(t("edit_image_delete", lang), "image_del")])
            continue
        if sid == "strip":
            strip_mark = "✅ " if strip_name_mentions else "⬜️ "
            rows.append([_btn(strip_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "ignore":
            if show_advanced:
                rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "categories":
            # Defaults editor shows categories; edit hides for upcoming/end.
            if show_advanced and show_categories and (
                for_defaults_editor or ((not is_upcoming) and not notify_on_end)
            ):
                rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "delay":
            if show_advanced and (for_defaults_editor or not is_upcoming):
                rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "end_edit":
            if show_advanced and notify_on_end and not for_defaults_editor:
                edit_mark = "✅ " if end_edit_live_alert else "⬜️ "
                rows.append(
                    [_btn(edit_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "repeat":
            if show_advanced and (
                for_defaults_editor
                or (
                    not is_upcoming
                    and not notify_on_category_change
                    and not notify_on_end
                )
            ):
                # Plain label like delay — opens minutes step, not an in-place toggle.
                rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "repeats":
            if show_advanced and show_repeats_overlap and (
                for_defaults_editor
                or (
                    not is_upcoming
                    and not notify_on_category_change
                    and not notify_on_end
                )
            ):
                rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "overlap":
            # Opens dedicated options screen (like cover) — plain label, not in-place toggle.
            if show_advanced and show_repeats_overlap and (
                for_defaults_editor or dest_type != "dm"
            ) and (
                for_defaults_editor
                or (
                    not is_upcoming
                    and not notify_on_category_change
                    and not notify_on_end
                )
            ):
                mark = (
                    "✅ "
                    if (block_overlap or block_repeat_when_last)
                    else ""
                )
                rows.append([_btn(mark + t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "delete":
            if show_advanced and (for_defaults_editor or dest_type != "dm"):
                delete_mark = "✅ " if delete_previous else "⬜️ "
                rows.append(
                    [_btn(delete_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "pin":
            if show_advanced and (for_defaults_editor or dest_type != "dm"):
                pin_mark = "✅ " if pin_message else "⬜️ "
                rows.append([_btn(pin_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "buttons":
            if show_advanced and show_custom_buttons:
                rows.append([_btn(t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "live_remind":
            if show_advanced and show_live_remind:
                remind_mark = "✅ " if attach_live_remind_button else "⬜️ "
                rows.append(
                    [_btn(remind_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "schedule_remind":
            if for_defaults_editor or schedule_reminder_configured:
                remind_mark = "✅ " if schedule_reminder_minutes > 0 else "⬜️ "
                rows.append(
                    [_btn(remind_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "schedule_block_repeats":
            if (
                is_upcoming
                and schedule_reminder_minutes > 0
                and (for_defaults_editor or schedule_reminder_configured)
            ):
                block_mark = "✅ " if schedule_reminder_block_repeats else "⬜️ "
                rows.append(
                    [_btn(block_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "schedule_cancel":
            if show_advanced and show_schedule_cancel:
                cancel_mark = "✅ " if notify_on_schedule_cancel else "⬜️ "
                rows.append(
                    [_btn(cancel_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "multistream":
            if show_advanced and show_multistream:
                ms_mark = "✅ " if multistream_count > 0 else "⬜️ "
                rows.append([_btn(ms_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "collab":
            if show_advanced and show_collab:
                collab_mark = "✅ " if notify_on_collab else "⬜️ "
                rows.append(
                    [_btn(collab_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
        if sid == "top_donations":
            if show_advanced and show_top_donations:
                top_mark = "✅ " if top_donations else "⬜️ "
                rows.append([_btn(top_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)])
            continue
        if sid == "preview":
            if show_link_preview:
                preview_on = not disable_link_preview
                preview_mark = "✅ " if preview_on else "⬜️ "
                rows.append(
                    [_btn(preview_mark + t(ADVOPT_LABEL_KEY[sid], lang), field)]
                )
            continue
    if for_defaults_editor:
        rows.append(
            [
                InlineKeyboardButton(
                    t("stream_defaults_save", lang),
                    callback_data="defedit:0:save",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    btn("wizard_cancel", lang),
                    callback_data="defedit:0:cancel",
                )
            ]
        )
        return InlineKeyboardMarkup(rows)
    if show_apply_defaults:
        apply_mark = "✅ " if use_stream_defaults else "⬜️ "
        rows.append(
            [
                _plain(
                    apply_mark + t("edit_apply_defaults", lang),
                    "apply_defaults",
                    f"edit_f:{sub_id}:apply_defaults",
                )
            ]
        )
    rows.append(
        [_plain(t("edit_dest", lang), "dest", f"edit_f:{sub_id}:dest")]
    )
    rows.extend(
        [
            [
                _plain(
                    t("edit_change_type", lang),
                    "change_type",
                    f"edit_f:{sub_id}:change_type",
                )
            ],
            [
                _plain(
                    t("edit_copy", lang),
                    "copy",
                    f"edit_f:{sub_id}:copy",
                )
            ],
            [
                _plain(
                    t("edit_copy_change", lang),
                    "copy_change",
                    f"edit_f:{sub_id}:copy_change",
                )
            ],
        ]
    )
    if show_test_alert:
        rows.append(
            [
                _plain(
                    t("btn_setup_test_alert", lang),
                    "test_alert",
                    f"{prefix}:{sub_id}:test_alert",
                )
            ]
        )
    if section and not for_defaults_editor:
        return _sectioned_edit_keyboard(
            sub_id,
            lang,
            built,
            section=section,
            edit_values=edit_values or {},
            dest_type=dest_type,
        )
    return InlineKeyboardMarkup(rows)


def _sectioned_edit_keyboard(
    sub_id: int,
    lang: str,
    built: list[tuple[str, InlineKeyboardButton]],
    *,
    section: str,
    edit_values: dict[str, str],
    dest_type: str,
) -> InlineKeyboardMarkup:
    from alert_settings import (
        EDIT_FIELD_SECTION,
        EDIT_SECTION_ORDER,
        EDIT_SECTION_TITLE_KEY,
        EDIT_SHORT_LABEL_KEY,
    )

    by_section: dict[str, list[tuple[str, InlineKeyboardButton]]] = {
        name: [] for name in EDIT_SECTION_ORDER
    }
    dest_btn: InlineKeyboardButton | None = None
    root_extra: list[tuple[str, InlineKeyboardButton]] = []
    for field, button in built:
        if field == "dest":
            dest_btn = button
            continue
        bucket = EDIT_FIELD_SECTION.get(field)
        if bucket == "root":
            root_extra.append((field, button))
        elif bucket in by_section:
            by_section[bucket].append((field, button))

    def _relabel(field: str, button: InlineKeyboardButton) -> InlineKeyboardButton:
        if field in ("image_del", "change_type", "copy", "copy_change", "test_alert"):
            return button
        key = EDIT_SHORT_LABEL_KEY.get(field)
        if not key:
            return button
        base = t(key, lang).replace("⭐", "").strip()
        star = " ⭐" if "⭐" in (button.text or "") or "⭐" in t(key, lang) else ""
        value = edit_values.get(field)
        text = f"{base}: {value}{star}" if value else f"{base}{star}"
        if is_disabled_inline_button(button):
            return disabled_inline_button(text)
        return InlineKeyboardButton(text, callback_data=button.callback_data)

    rows: list[list[InlineKeyboardButton]] = []
    if section == "root":
        for name in EDIT_SECTION_ORDER:
            if not by_section[name]:
                continue
            rows.append(
                [
                    InlineKeyboardButton(
                        t(EDIT_SECTION_TITLE_KEY[name], lang),
                        callback_data=f"edit_sec:{sub_id}:{name}",
                    )
                ]
            )
        dest_now = edit_values.get("dest") or dest_label(dest_type, lang)
        rows.append(
            [
                InlineKeyboardButton(
                    t("edit_dest_now", lang, dest=dest_now),
                    callback_data=f"edit_f:{sub_id}:dest",
                )
            ]
        )
        for field, button in root_extra:
            rows.append([_relabel(field, button)])
        return InlineKeyboardMarkup(rows)

    for field, button in by_section.get(section, []):
        rows.append([_relabel(field, button)])
    rows.append(
        [
            InlineKeyboardButton(
                btn("wizard_back", lang),
                callback_data=f"edit_sec:{sub_id}:root",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def edit_bool_keyboard(sub_id: int, field: str, lang: str) -> InlineKeyboardMarkup:
    if field == "preview":
        # preview_no = show preview (positive); preview_yes = hide. Yes/On first.
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(t("preview_no", lang), callback_data=f"edit_set:{sub_id}:preview:0")],
                [InlineKeyboardButton(t("preview_yes", lang), callback_data=f"edit_set:{sub_id}:preview:1")],
            ]
        )
    if field == "repeat":
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(t("repeat_yes", lang), callback_data=f"edit_set:{sub_id}:repeat:1")],
                [InlineKeyboardButton(t("repeat_no", lang), callback_data=f"edit_set:{sub_id}:repeat:0")],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t("delete_old_yes", lang), callback_data=f"edit_set:{sub_id}:delete_old:1")],
            [InlineKeyboardButton(t("delete_old_no", lang), callback_data=f"edit_set:{sub_id}:delete_old:0")],
        ]
    )


def dest_label(dest_type: str, lang: str) -> str:
    dest = (dest_type or "").strip() or "unset"
    key = f"dest_label_{dest}"
    locale = lang if lang in SUPPORTED_LOCALES else DEFAULT_LOCALE
    if _STRINGS[locale].get(key) or _STRINGS[DEFAULT_LOCALE].get(key):
        return t(key, lang)
    return t("dest_label_unset", lang)
