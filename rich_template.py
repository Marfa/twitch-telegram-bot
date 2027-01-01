"""Telegram Rich Markdown alert templates (advanced_mode)."""
from __future__ import annotations

import re
from typing import Any

# Conservative: classic templates like "{username} is live" stay off this path.
_RICH_MD_RE = re.compile(
    r"(?m)^#{1,6}\s+\S"
    r"|^\s*[-*+]\s+\S"
    r"|^\s*\d+\.\s+\S"
    r"|^\s*>\s+\S"
    r"|^\|.+\|"
    r"|```"
    r"|\*\*[^*\n].+?\*\*"
    r"|~~.+?~~"
    r"|\|\|.+?\|\|"
    r"|==.+?=="
)

_MD_ESCAPE_RE = re.compile(r"([\\`*_{}\[\]()#+\-.!|>=~])")

# Values that must stay clickable / auto-detected as URLs.
RICH_URL_KEYS = frozenset(
    {
        "url",
        "gaugedb_url",
        "goodgame_url",
        "vkplay_url",
        "youtube_url",
        "tiktok_url",
        "guest_url",
        "rgg_url",
    }
)

TELEGRAM_RICH_TEXT_LIMIT = 32768


def template_uses_rich_markdown(template: str) -> bool:
    """True when the stored template uses Telegram Rich Markdown constructs."""
    text = template or ""
    if not text:
        return False
    # HTML toolbar formatting stays on the classic ParseMode.HTML path.
    if _html_tags_present(text):
        return False
    return bool(_RICH_MD_RE.search(text))


def _html_tags_present(template: str) -> bool:
    from twitch import _TEMPLATE_HTML_RE, normalize_template_html

    return bool(_TEMPLATE_HTML_RE.search(normalize_template_html(template or "")))


def escape_rich_markdown(text: str) -> str:
    """Escape Rich Markdown specials in a placeholder value."""
    return _MD_ESCAPE_RE.sub(r"\\\1", text or "")


def rich_markdown_link(label: str, url: str | None, *, label_escaped: bool) -> str:
    text = label if label_escaped else escape_rich_markdown(label or "—")
    href = (url or "").strip()
    if not href:
        return text
    return f"[{text}]({href})"


def rich_markdown_to_plain(text: str) -> str:
    """Best-effort strip of Rich Markdown for unentitled / non-Telegram sends."""
    raw = text or ""
    if not raw:
        return ""
    out = raw
    out = re.sub(r"```(?:\w+)?\n?(.*?)```", r"\1", out, flags=re.S)
    out = re.sub(r"`([^`]+)`", r"\1", out)
    out = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", out)
    out = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", out)
    out = re.sub(r"(?m)^#{1,6}\s+", "", out)
    out = re.sub(r"(?m)^\s*[-*+]\s+", "", out)
    out = re.sub(r"(?m)^\s*\d+\.\s+", "", out)
    out = re.sub(r"(?m)^\s*>\s?", "", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"\1", out)
    out = re.sub(r"__(.+?)__", r"\1", out)
    out = re.sub(r"~~(.+?)~~", r"\1", out)
    out = re.sub(r"\|\|(.+?)\|\|", r"\1", out)
    out = re.sub(r"==(.+?)==", r"\1", out)
    out = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", out)
    out = re.sub(r"(?<!_)_(?!_)(.+?)(?<!_)_(?!_)", r"\1", out)
    return out.replace("\\|", "|")


def rich_visible_length(text: str) -> int:
    from twitch import telegram_utf16_length

    return telegram_utf16_length(rich_markdown_to_plain(text or ""))


async def reject_unentitled_rich_template(
    update: Any,
    context: Any,
    template: str,
    lang: str,
    stay_state: int,
) -> int | None:
    """Keep the wizard on the template step when a free user sends Rich Markdown."""
    if not template_uses_rich_markdown(template):
        return None
    import premium as prem
    from bot_helpers import reply_chat_id
    from i18n import t
    from premium_handlers import send_premium_screen

    user = update.effective_user
    if user is None:
        return stay_state
    db = context.application.bot_data["db"]
    channel = None
    raw = (context.user_data or {}).get("twitch_username")
    if raw:
        channel = str(raw)
    if await prem.has_feature(
        context.bot, db, user.id, "advanced_mode", channel=channel
    ):
        return None
    from telegram.constants import ParseMode
    from i18n import wizard_nav_inline

    await context.bot.send_message(
        reply_chat_id(update),
        t("rich_template_premium_only", lang),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=wizard_nav_inline(lang, back=True),
    )
    await send_premium_screen(
        context.bot,
        user.id,
        lang,
        db,
        update=update,
        context=context,
        source="rich_template",
        feature="advanced_mode",
    )
    return stay_state


def maybe_plain_unentitled_template(template: str) -> str:
    if template_uses_rich_markdown(template):
        return rich_markdown_to_plain(template)
    return template
