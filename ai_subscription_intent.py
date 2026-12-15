"""Groq structured intent for free-text subscription create (classic alerts only)."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ai_clips import GroqUnavailable, groq_api_ready, groq_chat_completion

logger = logging.getLogger(__name__)

ALLOWED_ALERT_TYPES = frozenset({"live", "end", "category", "upcoming"})
ALLOWED_DEST = frozenset({"dm", "group", "channel"})
# Non-Twitch platforms use the simplified (live-only) alert flow.
EXTERNAL_PLATFORMS = frozenset({"youtube", "tiktok", "vkplay", "goodgame", "kick"})
PLATFORMS = frozenset({"twitch"}) | EXTERNAL_PLATFORMS

_PLATFORM_ALIASES = {
    "twitch": "twitch",
    "твич": "twitch",
    "твитч": "twitch",
    "youtube": "youtube",
    "yt": "youtube",
    "ютуб": "youtube",
    "tiktok": "tiktok",
    "тикток": "tiktok",
    "тик ток": "tiktok",
    "vkplay": "vkplay",
    "vk play": "vkplay",
    "vkvideo": "vkplay",
    "vk video": "vkplay",
    "vk": "vkplay",
    "вк": "vkplay",
    "вк плей": "vkplay",
    "goodgame": "goodgame",
    "gg": "goodgame",
    "гудгейм": "goodgame",
    "kick": "kick",
    "кик": "kick",
}


def normalize_platform(raw: Any) -> str | None:
    """Model platform value → canonical slug. Empty means Twitch. None = unknown."""
    key = str(raw or "").strip().lower().replace("-", " ").replace("_", " ")
    key = re.sub(r"\s+", " ", key)
    if not key:
        return "twitch"
    return _PLATFORM_ALIASES.get(key) or _PLATFORM_ALIASES.get(
        key.replace(" ", "")
    )
ADVANCED_HINTS = frozenset(
    {
        "delay",
        "ignore_keywords",
        "category_filter",
        "image",
        "custom_buttons",
        "multistream",
        "delete_previous",
        "pin",
        "repeat",
        "overlap",
        "schedule_reminder",
        "chat_button",
        "silent",
        "strip_name",
        "link_preview",
        "streamer_topic",
        "top_donations",
    }
)

_SYSTEM_PROMPT = """You extract stream-alert subscription intents for a Telegram bot.

Reply with ONE JSON object only. No markdown. No prose. No answers to questions.

Schema when the user wants to create a stream alert subscription:
{"ok":true,"platform":"twitch"|"youtube"|"tiktok"|"vkplay"|"goodgame"|"kick","alert_type":"live"|"end"|"category"|"upcoming","twitch_login":"<channel login/handle without @>","stream_url":"<stream URL for non-Twitch platforms, or null>","dest":"dm"|"group"|"channel"|null,"message_template":"<optional telegram template with {username} {game} {name} {url} or null>","advanced_requested":["delay","ignore_keywords",...]}

Rules:
- ok=true ONLY for creating/configuring a stream alert subscription (go-live, end, category change, upcoming schedule).
- platform: "twitch" by default when the text does not name a platform. Use "youtube", "tiktok", "vkplay", "goodgame" or "kick" when the text names that platform or contains its link. Recognize names in any language (e.g. «ютуб», «тикток», «вк плей», «гудгейм», «кик»).
- stream_url: the stream/channel URL for a non-Twitch platform (youtube.com, youtu.be, tiktok.com, vkvideo.ru, goodgame.ru, kick.com). null otherwise.
- Non-Twitch platforms support alert_type "live" only. If the user asks for end/category/upcoming on such a platform: {"ok":false,"reason":"unsupported"}.
- twitch_login: channel login or handle from the text. Strip @ and URLs to login. Required for ok=true on any platform.
- A bare Twitch login, @login, or twitch.tv/<login> URL alone (no other request) is ok=true with platform=twitch, alert_type=live, dest=dm, message_template=null.
- alert_type default "live" if unspecified.
- dest: dm=private messages, group=Telegram group, channel=Telegram channel. null if unspecified (treated as dm).
- message_template: only if the user dictated alert text; else null. Keep placeholders like {username}.
- advanced_requested: list any premium/advanced options the user explicitly asked for (delay, ignore keywords, custom buttons, pin, delete previous, etc.). Empty list if none.
- If the user asks about anything else (chat, jokes, help, coding, AI clips, schedule publish, FACEIT, Drops, game watch, releases, giveaways, general Q&A), or the text is not a subscription request:
  {"ok":false,"reason":"not_subscription"}
- If it seems like a subscription but critical fields are missing/ambiguous:
  {"ok":false,"reason":"unclear"}
- If they want unsupported alert kinds (Drops, FACEIT, game watch, releases, giveaways):
  {"ok":false,"reason":"unsupported"}
Never invent a channel login that is not present or clearly implied in the user text.
Never output assistant chatter."""


@dataclass(frozen=True)
class SubscriptionIntent:
    alert_type: str
    twitch_login: str
    dest: str
    message_template: str | None = None
    advanced_requested: list[str] = field(default_factory=list)
    platform: str = "twitch"
    stream_url: str = ""


@dataclass(frozen=True)
class IntentReject:
    reason: str  # not_subscription | unclear | unsupported | parse_error | unavailable


def _strip_code_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_intent_payload(raw: str) -> SubscriptionIntent | IntentReject:
    """Validate model JSON; never returns free-form model text."""
    text = _strip_code_fence(raw)
    if not text:
        return IntentReject("parse_error")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Tolerate a single embedded object.
        match = re.search(r"\{.*\}", text, flags=re.S)
        if not match:
            return IntentReject("parse_error")
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return IntentReject("parse_error")
    if not isinstance(data, dict):
        return IntentReject("parse_error")
    if data.get("ok") is not True:
        reason = str(data.get("reason") or "not_subscription").strip().lower()
        if reason not in ("not_subscription", "unclear", "unsupported"):
            reason = "not_subscription"
        return IntentReject(reason)

    alert_type = str(data.get("alert_type") or "live").strip().lower()
    if alert_type not in ALLOWED_ALERT_TYPES:
        return IntentReject("unsupported")

    platform = normalize_platform(data.get("platform"))
    if platform is None:
        return IntentReject("unsupported")

    stream_url = str(
        data.get("stream_url") or data.get("url") or ""
    ).strip()[:500]
    parsed_channel = None
    if stream_url:
        from stream_platforms import parse_external_stream_url

        parsed_channel = parse_external_stream_url(stream_url)
        if parsed_channel is not None:
            # A real non-Twitch link outranks a misspelled platform value.
            platform = parsed_channel.platform
            stream_url = parsed_channel.url or stream_url

    login = str(data.get("twitch_login") or "").strip().lstrip("@")
    login = login.split("/")[-1].split("?")[0].strip()
    if platform == "twitch":
        login = login.lower()
        if not login or not re.fullmatch(r"[a-z0-9_]{3,25}", login):
            return IntentReject("unclear")
    else:
        if not login and parsed_channel is not None:
            login = parsed_channel.channel_id
        if not login or not re.fullmatch(r"[\w.\-]{2,64}", login, re.UNICODE):
            return IntentReject("unclear")
        if alert_type != "live":
            return IntentReject("unsupported")

    dest_raw = data.get("dest")
    if dest_raw is None or dest_raw == "":
        dest = "dm"
    else:
        dest = str(dest_raw).strip().lower()
        if dest in ("private", "ls", "dm", "личка", "лс"):
            dest = "dm"
        elif dest in ("group", "группы", "группа", "chat"):
            dest = "group"
        elif dest in ("channel", "канал"):
            dest = "channel"
        if dest not in ALLOWED_DEST:
            dest = "dm"

    tmpl = data.get("message_template")
    message_template = None
    if isinstance(tmpl, str) and tmpl.strip():
        message_template = tmpl.strip()[:1000]

    advanced: list[str] = []
    adv_raw = data.get("advanced_requested") or []
    if isinstance(adv_raw, list):
        for item in adv_raw:
            key = str(item or "").strip().lower().replace(" ", "_")
            if key in ADVANCED_HINTS and key not in advanced:
                advanced.append(key)

    return SubscriptionIntent(
        alert_type=alert_type,
        twitch_login=login,
        dest=dest,
        message_template=message_template,
        advanced_requested=advanced,
        platform=platform,
        stream_url=stream_url,
    )


def try_bare_channel_intent(user_text: str) -> SubscriptionIntent | None:
    """Username / @login / standalone twitch.tv URL → default live+DM alert.

    Used before Groq so a lone channel continues the create wizard without
    needing prose like «alert when … goes live».
    """
    from twitch import (
        TWITCH_PATH_RESERVED,
        TWITCH_TEAM_URL_RE,
        TWITCH_URL_RE,
        USERNAME_RE,
    )

    text = (user_text or "").strip()
    if not text:
        return None
    # Standalone profile link may carry ?lang= / #… — strip before fullmatch.
    text = text.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if not text:
        return None
    # Non-Twitch stream link alone (YouTube / TikTok / VK Play / GoodGame / Kick).
    from stream_platforms import (
        looks_like_external_stream_url,
        parse_external_stream_url,
    )

    if looks_like_external_stream_url(text):
        ext = parse_external_stream_url(text)
        if ext is not None:
            return SubscriptionIntent(
                alert_type="live",
                twitch_login=ext.channel_id,
                dest="dm",
                message_template=None,
                advanced_requested=[],
                platform=ext.platform,
                stream_url=ext.url,
            )
    if TWITCH_TEAM_URL_RE.fullmatch(text):
        return None
    login: str | None = None
    url_match = TWITCH_URL_RE.fullmatch(text)
    if url_match:
        login = url_match.group(1).lower()
    else:
        cleaned = text.lstrip("@").lower()
        if USERNAME_RE.fullmatch(cleaned):
            login = cleaned
    if not login or login in TWITCH_PATH_RESERVED:
        return None
    return SubscriptionIntent(
        alert_type="live",
        twitch_login=login,
        dest="dm",
        message_template=None,
        advanced_requested=[],
    )


def extract_subscription_intent(user_text: str) -> SubscriptionIntent | IntentReject:
    """Call Groq; map any failure / off-topic to IntentReject (no model prose)."""
    text = (user_text or "").strip()
    if not text:
        return IntentReject("unclear")
    if len(text) > 2000:
        text = text[:2000]
    bare = try_bare_channel_intent(text)
    if bare is not None:
        return bare
    if not groq_api_ready():
        return IntentReject("unavailable")
    try:
        raw = groq_chat_completion(
            [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            max_tokens=400,
            json_mode=True,
        )
    except GroqUnavailable:
        return IntentReject("unavailable")
    except Exception:
        logger.exception("ai_subscription groq failed")
        return IntentReject("unavailable")
    return parse_intent_payload(raw)


def intent_to_dict(intent: SubscriptionIntent) -> dict[str, Any]:
    return {
        "alert_type": intent.alert_type,
        "twitch_login": intent.twitch_login,
        "dest": intent.dest,
        "message_template": intent.message_template,
        "advanced_requested": list(intent.advanced_requested),
        "platform": intent.platform,
        "stream_url": intent.stream_url,
    }


def intent_from_dict(data: dict[str, Any] | None) -> SubscriptionIntent | None:
    if not isinstance(data, dict):
        return None
    parsed = parse_intent_payload(json.dumps({"ok": True, **data}))
    return parsed if isinstance(parsed, SubscriptionIntent) else None
