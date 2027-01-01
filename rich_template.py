"""Telegram Rich Markdown alert templates (advanced_mode)."""
from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from typing import Any

logger = logging.getLogger(__name__)

# Conservative: classic templates like "{username} is live" stay off this path.
_RICH_MD_RE = re.compile(
    r"(?m)^#{1,6}\s+\S"
    r"|^\s*[-*+]\s+\S"
    r"|^\s*\d+\.\s+\S"
    r"|^\s*>\s+\S"
    r"|^\|.+\|"
    r"|```"
    r"|\*\*[^*\n].+?\*\*"
    r"|\*(?=\S)[^*\n]+?\*"
    r"|\[[^\]\n]+\]\([^)\n]+\)"
    r"|`[^`\n]+`"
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


# Inline tags with no Markdown equivalent that Rich Markdown still parses
# inside the markdown field — they must not push the template to classic HTML.
_RICH_INLINE_HTML_RE = re.compile(r"</?(?:u|ins|sub|sup)\b[^>]*>", re.IGNORECASE)


def _html_tags_present(template: str) -> bool:
    from twitch import _TEMPLATE_HTML_RE, normalize_template_html

    text = _RICH_INLINE_HTML_RE.sub(
        "", normalize_template_html(template or "")
    )
    return bool(_TEMPLATE_HTML_RE.search(text))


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


# --- Telegram HTML (message.text_html) → Rich Markdown ---------------------
#
# Attach → Article arrives as text + entities; message_text_for_template
# stores it as Telegram HTML. For advanced_mode users we convert that HTML to
# Rich Markdown so the alert goes out via sendRichMessage. Inline tags that
# have no Markdown syntax (<u>, <ins>, <sub>, <sup>) pass through as HTML —
# Rich Markdown parses them inline.

_MD_LITERAL_RE = re.compile(r"([\\`*_\[\]~|=])")
_MD_LINE_START_RE = re.compile(r"(?m)^(\s*)([#>\-+])")
_MD_OL_START_RE = re.compile(r"(?m)^(\s*)(\d{1,9})([.)])")
_RICH_LINK_RE = re.compile(r"\x00a([^\x00]*)\x00(.*?)\x00/a\x00", re.S)
_RICH_EMOJI_RE = re.compile(r"\x00e([^\x00]*)\x00(.*?)\x00/e\x00", re.S)

_INLINE_MARKERS = {
    "b": ("**", "**"),
    "strong": ("**", "**"),
    "i": ("*", "*"),
    "em": ("*", "*"),
    "s": ("~~", "~~"),
    "strike": ("~~", "~~"),
    "del": ("~~", "~~"),
    "tg-spoiler": ("||", "||"),
    "u": ("<u>", "</u>"),
    "ins": ("<u>", "</u>"),
    "sub": ("<sub>", "</sub>"),
    "sup": ("<sup>", "</sup>"),
}


_PLACEHOLDER_SPAN_RE = re.compile(r"\{[^{}\n]*\}")
_PLACEHOLDER_SENTINEL_RE = re.compile(r"\x00P(\d+)\x00")


def _escape_rich_literal(text: str) -> str:
    """Escape Markdown-significant chars in literal template text.

    ``{placeholder}`` spans are stashed first so tokens like
    ``{viewer_count}`` keep their underscores.
    """
    s = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    spans: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        spans.append(m.group(0))
        return f"\x00P{len(spans) - 1}\x00"

    s = _PLACEHOLDER_SPAN_RE.sub(_stash, s)
    s = _MD_LITERAL_RE.sub(r"\\\1", s)
    s = _MD_LINE_START_RE.sub(r"\1\\\2", s)
    s = _MD_OL_START_RE.sub(r"\1\2\\\3", s)
    return _PLACEHOLDER_SENTINEL_RE.sub(
        lambda m: spans[int(m.group(1))], s
    )


class _HtmlToRichMarkdownParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.pos = 0
        self.ends_nl = True
        self.stack: list[tuple[str, str]] = []
        self.pre_parts: list[str] | None = None
        self.quote_pos: list[int] = []

    def _emit(self, s: str) -> None:
        if not s:
            return
        self.parts.append(s)
        self.pos += len(s)
        self.ends_nl = s.endswith("\n")

    def _ensure_nl(self) -> None:
        if not self.ends_nl:
            self._emit("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self._start(tag, attrs)
        self.handle_endtag(tag)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.pre_parts is not None:
            return
        if tag == "pre":
            self._ensure_nl()
            self._emit("```\n")
            self.pre_parts = []
            return
        if tag == "blockquote":
            self._ensure_nl()
            self.quote_pos.append(self.pos)
            return
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self._emit(f"\x00a{href}\x00")
            self.stack.append(("a", "\x00/a\x00"))
            return
        if tag == "tg-emoji":
            emoji_id = dict(attrs).get("emoji-id") or ""
            self._emit(f"\x00e{emoji_id}\x00")
            self.stack.append(("tg-emoji", "\x00/e\x00"))
            return
        if tag == "code":
            self._emit("`")
            self.stack.append(("code", "`"))
            return
        if tag == "span":
            classes = (dict(attrs).get("class") or "")
            if "tg-spoiler" in classes:
                self._emit("||")
                self.stack.append(("span", "||"))
            return
        marker = _INLINE_MARKERS.get(tag)
        if marker:
            self._emit(marker[0])
            self.stack.append((tag, marker[1]))

    def handle_endtag(self, tag: str) -> None:
        if self.pre_parts is not None:
            if tag == "pre":
                content = "".join(self.pre_parts)
                self.pre_parts = None
                self._emit(content)
                if not self.ends_nl:
                    self._emit("\n")
                self._emit("```\n")
            return
        if tag == "blockquote":
            if not self.quote_pos:
                return
            pos = self.quote_pos.pop()
            full = "".join(self.parts)
            inner = full[pos:]
            self.parts = [full[:pos]]
            self.pos = pos
            lines = inner.split("\n")
            while lines and not lines[-1].strip():
                lines.pop()
            quoted = ["> " + line if line.strip() else ">" for line in lines]
            self._emit("\n".join(quoted) + "\n")
            return
        # Close inline markers; tolerate mismatched nesting.
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                while len(self.stack) > i:
                    _, close = self.stack.pop()
                    self._emit(close)
                return

    def handle_data(self, data: str) -> None:
        if self.pre_parts is not None:
            self.pre_parts.append(data)
            return
        if self.stack and self.stack[-1][0] == "code":
            self._emit(data)
            return
        self._emit(_escape_rich_literal(data))

    def getvalue(self) -> str:
        text = "".join(self.parts)
        text = _RICH_EMOJI_RE.sub(
            lambda m: f"![{m.group(2) or '👍'}](tg://emoji?id={m.group(1)})",
            text,
        )

        def _link(m: re.Match[str]) -> str:
            href, label = m.group(1), m.group(2)
            if not href:
                return label
            return f"[{label or href}]({href})"

        text = _RICH_LINK_RE.sub(_link, text)
        # Drop sentinels left by unclosed/malformed tags.
        return re.sub(r"\x00[/ae][^\x00]*\x00|\x00[/ae]\x00", "", text).strip()


def html_to_rich_markdown(template: str) -> str:
    """Convert Telegram HTML (``message.text_html``) to Rich Markdown.

    Returns "" when the input has no tags — callers should keep the original.
    """
    from twitch import _TEMPLATE_HTML_RE, normalize_template_html

    raw = normalize_template_html(template or "")
    if not _TEMPLATE_HTML_RE.search(raw):
        return ""
    parser = _HtmlToRichMarkdownParser()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        logger.exception("html_to_rich_markdown failed")
        return ""
    return parser.getvalue()


async def maybe_convert_template_to_rich(
    bot: Any,
    db: Any,
    user_id: int,
    template: str,
    *,
    channel: str | None = None,
) -> str:
    """Store an HTML alert template (e.g. Attach → Article) as Rich Markdown
    when the user has ``advanced_mode``; otherwise return it unchanged."""
    text = template or ""
    if not text:
        return text
    # Cheap pure conversion first: templates without Telegram tags (incl.
    # {game_igdb}-style placeholder links) return "" and stay untouched.
    converted = html_to_rich_markdown(text)
    if not converted:
        return text
    import premium as prem

    if not await prem.has_feature(
        bot, db, user_id, "advanced_mode", channel=channel
    ):
        return text
    return converted
