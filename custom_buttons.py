"""Custom URL buttons under alert messages (Premium advanced_mode)."""
from __future__ import annotations

import json
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, WebAppInfo

CUSTOM_BUTTONS_MAX = 10
CUSTOM_BUTTON_TEXT_MAX = 64
BETA_FEATURE_ID = "custom-buttons"
FEATURE_ID = "custom_buttons"

# Bot API style values (empty = client default). Callback ids use "default" for empty.
BUTTON_STYLE_API = ("", "primary", "success", "danger")
BUTTON_STYLE_CHOICES = ("default", "primary", "success", "danger")
BUTTON_STYLE_LABEL_KEYS = {
    "default": "button_style_default",
    "primary": "button_style_primary",
    "success": "button_style_success",
    "danger": "button_style_danger",
}


def normalize_button_style(raw: str | None) -> str:
    """Return Bot API style ('primary'|'success'|'danger') or '' for default."""
    v = (raw or "").strip().lower()
    if v in ("primary", "success", "danger"):
        return v
    return ""


def _fold_color_token(raw: str | None) -> str:
    return (raw or "").strip().casefold().replace("ё", "е")


# User-facing color names (all bot locales) plus Bot API / EN aliases.
_BUTTON_COLOR_ALIASES = {
    "синий": "primary",
    "blue": "primary",
    "blu": "primary",
    "azul": "primary",
    "синій": "primary",
    "primary": "primary",
    "зеленый": "success",
    "зелений": "success",
    "green": "success",
    "verde": "success",
    "success": "success",
    "красный": "danger",
    "red": "danger",
    "rosso": "danger",
    "rojo": "danger",
    "червоний": "danger",
    "danger": "danger",
}


def parse_button_color(raw: str | None) -> str | None:
    """Map a color token to Bot API style.

    Empty / missing → ``''`` (default). Unknown token → ``None``.
    """
    folded = _fold_color_token(raw)
    if not folded:
        return ""
    return _BUTTON_COLOR_ALIASES.get(folded)


def parse_url_and_style(rest: str) -> tuple[str, str] | None:
    """Parse ``url`` or ``url | color`` after the anchor pipe.

    Returns ``(url, style)`` or ``None`` if the URL or color is invalid.
    """
    raw = (rest or "").strip()
    if not raw:
        return None
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) == 1:
        url = parts[0]
        style = ""
    else:
        color = parse_button_color(parts[-1])
        if color is None:
            return None
        url = "|".join(parts[:-1]).strip()
        style = color
    if not url or not is_valid_button_url(url):
        return None
    return url, style


def button_style_choice_id(raw: str | None) -> str:
    style = normalize_button_style(raw)
    return style if style else "default"


def button_style_from_choice(choice: str | None) -> str:
    v = (choice or "").strip().lower()
    if v in ("primary", "success", "danger"):
        return v
    return ""


def styled_inline_button(
    text: str,
    *,
    url: str | None = None,
    web_app: WebAppInfo | None = None,
    callback_data: str | None = None,
    style: str = "",
    icon_custom_emoji_id: str | None = None,
) -> InlineKeyboardButton:
    """Build an InlineKeyboardButton with optional Bot API 9.4 style / icon."""
    kwargs: dict = {"text": text}
    if url is not None:
        kwargs["url"] = url
    if web_app is not None:
        kwargs["web_app"] = web_app
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    icon = (icon_custom_emoji_id or "").strip()
    if icon:
        kwargs["icon_custom_emoji_id"] = icon
    api_style = normalize_button_style(style)
    if api_style:
        # api_kwargs works on PTB 21+; first-class style= arrived later.
        kwargs["api_kwargs"] = {"style": api_style}
    return InlineKeyboardButton(**kwargs)


def _entity_type_name(entity) -> str:
    raw = getattr(entity, "type", None)
    if raw is None:
        return ""
    return str(getattr(raw, "value", None) or raw)


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _utf16_slice(text: str, offset: int, length: int) -> str:
    encoded = text.encode("utf-16-le")
    start = max(0, offset) * 2
    end = max(0, offset + length) * 2
    return encoded[start:end].decode("utf-16-le")


def _remove_utf16_span(text: str, offset: int, length: int) -> str:
    encoded = text.encode("utf-16-le")
    start = max(0, offset) * 2
    end = max(0, offset + length) * 2
    return (encoded[:start] + encoded[end:]).decode("utf-16-le")


# Bot API keeps ``icon_custom_emoji_id`` for DM/group when the bot owner has
# Premium. Channels silently drop it for this bot (verified live) even with
# multiple ``active_usernames`` — treat channel like Discord: unicode fallback.
_BUTTON_ICON_DEST_TYPES = frozenset({"dm", "group"})


def button_icon_supported(dest_type: str | None) -> bool:
    return (dest_type or "").strip().lower() in _BUTTON_ICON_DEST_TYPES


def resolve_button_label_and_icon(
    btn: dict[str, str],
    *,
    dest_type: str | None = None,
) -> tuple[str, str | None]:
    """Return ``(label, icon_custom_emoji_id)`` for alert delivery.

    Premium custom emoji → left via ``icon_custom_emoji_id`` in DM / groups.
    Channels (and Discord / …) get unicode ``icon_fallback`` on the left instead —
    Telegram strips button icons / custom-emoji entities from channel posts unless
    the bot truly has Fragment custom-emoji rights (extra usernames alone is not
    enough in practice). Regular unicode emoji stay in ``text`` where typed.
    """
    text = str(btn.get("text") or "").strip()
    icon = str(btn.get("icon_custom_emoji_id") or "").strip() or None
    fallback = str(btn.get("icon_fallback") or "").strip()
    if button_icon_supported(dest_type) and icon:
        return text[:CUSTOM_BUTTON_TEXT_MAX], icon
    if icon and fallback:
        # Channel / Discord / … — mirror "icon on the left" with the fallback glyph.
        if not text.startswith(fallback):
            text = f"{fallback} {text}".strip() if text else fallback
    return text[:CUSTOM_BUTTON_TEXT_MAX], None


def parse_custom_buttons(raw: str | None) -> list[dict[str, str]]:
    """Parse stored JSON into up to CUSTOM_BUTTONS_MAX button dicts.

    Each item: ``text``, ``url``, optional ``style``, ``icon_custom_emoji_id`` /
    ``icon_fallback``. ``style`` is kept when the key is present (including
    empty = default) so a saved button does not inherit a legacy global color.
    """
    if not raw or not str(raw).strip():
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        url = str(item.get("url") or "").strip()
        if not text or not url or not is_valid_button_url(url):
            continue
        row: dict[str, str] = {"text": text[:CUSTOM_BUTTON_TEXT_MAX], "url": url}
        if "style" in item:
            row["style"] = normalize_button_style(str(item.get("style") or ""))
        icon = str(item.get("icon_custom_emoji_id") or "").strip()
        if icon:
            row["icon_custom_emoji_id"] = icon
        fallback = str(item.get("icon_fallback") or "").strip()
        if fallback:
            row["icon_fallback"] = fallback
        out.append(row)
        if len(out) >= CUSTOM_BUTTONS_MAX:
            break
    return out


def dump_custom_buttons(buttons: list[dict[str, str]] | None) -> str:
    cleaned = parse_custom_buttons(json.dumps(buttons or [], ensure_ascii=False))
    if not cleaned:
        return "[]"
    return json.dumps(cleaned, ensure_ascii=False)


def is_valid_button_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc:
        return False
    return True


def parse_button_line(text: str) -> dict[str, str] | None:
    """Parse ``Anchor | https://…`` or ``Anchor | https://… | Color``."""
    raw = (text or "").strip()
    if "|" not in raw:
        return None
    anchor, _, rest = raw.partition("|")
    anchor = anchor.strip()
    parsed = parse_url_and_style(rest)
    if not anchor or not parsed:
        return None
    if len(anchor) > CUSTOM_BUTTON_TEXT_MAX:
        anchor = anchor[:CUSTOM_BUTTON_TEXT_MAX]
    url, style = parsed
    return {"text": anchor, "url": url, "style": style}


def parse_button_from_message(message) -> dict[str, str] | None:
    """Parse a user message into a button dict (text/url + optional custom emoji icon).

    Premium custom emoji anywhere in the anchor → ``icon_custom_emoji_id`` (always
    drawn on the left by Telegram) + ``icon_fallback`` for channel delivery.
    Only one custom emoji is kept (rightmost if several). All custom-emoji spans
    are stripped from the label; **regular** unicode emoji stay where typed.
    """
    text = getattr(message, "text", None) or ""
    pipe = text.find("|")
    if pipe < 0:
        return None
    left = text[:pipe]
    rest = text[pipe + 1 :]
    anchor = left.strip()
    parsed_rest = parse_url_and_style(rest)
    if not anchor or not parsed_rest:
        return None
    link, style = parsed_rest

    icon_id = ""
    icon_fallback = ""
    ents = getattr(message, "entities", None) or ()
    pipe_u16 = _utf16_len(text[:pipe])
    candidates: list[tuple[int, int, str]] = []
    for ent in ents:
        if _entity_type_name(ent) != "custom_emoji":
            continue
        off = int(getattr(ent, "offset", 0) or 0)
        length = int(getattr(ent, "length", 0) or 0)
        cid = str(getattr(ent, "custom_emoji_id", None) or "").strip()
        if length <= 0 or not cid:
            continue
        if off + length <= pipe_u16:
            candidates.append((off, length, cid))
    if candidates:
        candidates.sort(key=lambda row: row[0])
        pick_off, pick_len, icon_id = candidates[-1]
        icon_fallback = _utf16_slice(text, pick_off, pick_len).strip()
        # Strip every custom-emoji span before ``|`` (regular emoji in text stay).
        without = text
        for off, length, _cid in sorted(
            candidates, key=lambda row: row[0], reverse=True
        ):
            without = _remove_utf16_span(without, off, length)
        new_pipe = without.find("|")
        if new_pipe >= 0:
            trimmed = without[:new_pipe].strip()
            # Label was only custom emoji → keep fallback glyph (non-empty text).
            anchor = trimmed if trimmed else (icon_fallback or "•")
            parsed_after = parse_url_and_style(without[new_pipe + 1 :])
            if not parsed_after:
                return None
            link, style = parsed_after

    if len(anchor) > CUSTOM_BUTTON_TEXT_MAX:
        anchor = anchor[:CUSTOM_BUTTON_TEXT_MAX]
    row: dict[str, str] = {"text": anchor, "url": link, "style": style}
    if icon_id:
        row["icon_custom_emoji_id"] = icon_id
    if icon_fallback:
        row["icon_fallback"] = icon_fallback
    return row


def delivery_button_style(
    btn: dict[str, str], *, legacy_style: str | None = None
) -> str:
    """Per-button style; buttons saved before per-button color keep ``legacy_style``."""
    if "style" in btn:
        return normalize_button_style(btn.get("style"))
    return normalize_button_style(legacy_style)


def chunk_buttons(items: list, *, per_row: int = 2) -> list[list]:
    """Pack buttons into fixed-width rows (default 2), last row may be short."""
    if per_row < 1:
        per_row = 2
    return [items[i : i + per_row] for i in range(0, len(items), per_row)]
