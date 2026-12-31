"""GGLead partner buy link for RU game cards."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from i18n import t

BUY_URL = "https://gglead.org/go22483"


def with_buy_button(
    markup: InlineKeyboardMarkup | None,
    *,
    lang: str,
    page_url: str | None = None,
) -> InlineKeyboardMarkup | None:
    """Prepend IGDB «Подробнее» (all langs) and «Купить» (ru only) rows."""
    rows: list[list[InlineKeyboardButton]] = []
    if page_url:
        rows.append(
            [InlineKeyboardButton(t("game_details_button", lang), url=page_url)]
        )
    if str(lang or "").startswith("ru"):
        rows.append(
            [InlineKeyboardButton(t("game_buy_button", lang), url=BUY_URL)]
        )
    if not rows:
        return markup
    if markup and markup.inline_keyboard:
        rows.extend(list(markup.inline_keyboard))
    return InlineKeyboardMarkup(rows)
