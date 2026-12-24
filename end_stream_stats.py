"""Stream-end recap appended when «Статистика стрима» is on."""

from __future__ import annotations

from i18n import SUPPORTED_LOCALES, t

_VIEWER_PLATFORMS = frozenset({"twitch", "twitch_team", "youtube", "kick", "vkplay"})
_PEAK_PLATFORMS = frozenset({"twitch", "twitch_team", ""})


def _platform(platform: str | None) -> str:
    return (platform or "twitch").strip().lower() or "twitch"


def end_stream_stats_block(lang: str, platform: str | None = None) -> str:
    """Locale recap using placeholders that this platform actually fills."""
    plat = _platform(platform)
    lines = [
        t("end_stream_stats_heading", lang),
        t("end_stream_stats_duration", lang),
    ]
    if plat in _VIEWER_PLATFORMS or plat == "":
        lines.append(t("end_stream_stats_viewers", lang))
    if plat in _PEAK_PLATFORMS:
        lines.append(t("end_stream_stats_peak", lang))
        lines.append(t("end_stream_stats_avg", lang))
    return "\n".join(lines)


def _known_blocks(platform: str | None) -> tuple[str, ...]:
    return tuple(end_stream_stats_block(loc, platform) for loc in SUPPORTED_LOCALES)


def strip_end_stream_stats(template: str, platform: str | None = None) -> str:
    text = template or ""
    for block in _known_blocks(platform):
        if block:
            text = text.replace(block, "")
    return text.rstrip()


def template_has_end_stream_stats(
    template: str, platform: str | None = None
) -> bool:
    text = template or ""
    return any(block and block in text for block in _known_blocks(platform))


def with_end_stream_stats(
    template: str,
    lang: str,
    platform: str | None = None,
    *,
    enabled: bool = True,
) -> str:
    base = strip_end_stream_stats(template, platform)
    if not enabled:
        return base
    block = end_stream_stats_block(lang, platform)
    if not base:
        return block
    return f"{base}\n\n{block}"
