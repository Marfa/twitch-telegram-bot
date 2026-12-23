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
The user is already inside the create-alert wizard.

Reply with ONE JSON object only. No markdown. No prose. No answers to questions.

Schema when the user wants to create a stream alert subscription:
{"ok":true,"platform":"twitch"|"youtube"|"tiktok"|"vkplay"|"goodgame"|"kick","alert_type":"live"|"end"|"category"|"upcoming","twitch_login":"<channel login/handle without @>","stream_url":"<stream URL for non-Twitch platforms, or null>","dest":"dm"|"group"|"channel"|null,"message_template":"<optional telegram template with {username} {game} {name} {url} or null>","advanced_requested":["delay","ignore_keywords","image",...]}

Schema when the request is a stream alert but the channel login is missing:
{"ok":false,"reason":"need_login","platform":"twitch"|...,"alert_type":"live"|...,"dest":"dm"|"group"|"channel"|null,"message_template":"<generated or dictated template, or null>","advanced_requested":[...]}

Rules:
- ok=true ONLY for creating/configuring a stream alert subscription (go-live, end, category change, upcoming schedule) AND a channel login/handle/URL is present.
- platform: "twitch" by default when the text does not name a platform. Use "youtube", "tiktok", "vkplay", "goodgame" or "kick" when the text names that platform or contains its link. Recognize names in any language (e.g. «ютуб», «тикток», «вк плей», «гудгейм», «кик»).
- stream_url: the stream/channel URL for a non-Twitch platform (youtube.com, youtu.be, tiktok.com, vkvideo.ru, goodgame.ru, kick.com). null otherwise.
- Non-Twitch platforms support alert_type "live" only. If the user asks for end/category/upcoming on such a platform: {"ok":false,"reason":"unsupported"}.
- twitch_login: channel login or handle from the text. Strip @ and URLs to login. Required for ok=true on any platform.
- A bare Twitch login, @login, or twitch.tv/<login> URL alone (no other request) is ok=true with platform=twitch, alert_type=live, dest=dm, message_template=null.
- If the user wants a stream alert (or agrees to create one: «давай», «ок», «обычное», «yes») but does not name a channel: {"ok":false,"reason":"need_login",...}. Do NOT use unclear or not_subscription for a missing login.
- If a previous description is followed by a login/URL, combine them: keep the earlier template/style and set twitch_login from the follow-up.
- alert_type default "live" if unspecified. «при старте стрима» / go-live / «выходе в эфир» is live.
- dest: dm=private messages, group=Telegram group, channel=Telegram channel. «тг» / Telegram without a group is dm. null if unspecified (treated as dm). Discord («дс») is not a dest value — leave dest dm unless they asked for a Telegram group/channel.
- message_template: if the user dictated alert text, convert placeholders to {username} {name} {game} {url} ({name}=stream title, {game}=category). If they asked for a style («коротко», «в моем стиле», «без пафоса и капса») without dictating exact lines, generate a short matching template in the user's language. null only when they gave no text and no style.
- Custom cover / avatar / banner art: do not invent image files. Do not put "image" in advanced_requested for a user-uploaded cover.
- advanced_requested: list any premium/advanced options the user explicitly asked for (delay, ignore keywords, custom buttons, pin, delete previous, etc.). Empty list if none.
- Clips, highlights, нарезки, «клипы», «интересные моменты»: {"ok":false,"reason":"ai_clips"}
- If the user asks about anything else (chat, jokes, help, coding, schedule publish, FACEIT, Drops, game watch, releases, giveaways, general Q&A), or the text is not a subscription request:
  {"ok":false,"reason":"not_subscription"}
- If it seems like a subscription but the request is ambiguous for a reason other than a missing login:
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
class IntentNeedLogin:
    """Alert request is clear enough, but the channel login is still missing."""

    alert_type: str = "live"
    dest: str = "dm"
    message_template: str | None = None
    advanced_requested: list[str] = field(default_factory=list)
    platform: str = "twitch"
    stream_url: str = ""
    cover_requested: bool = False
    prompt_text: str = ""


@dataclass(frozen=True)
class IntentReject:
    reason: str  # not_subscription | unclear | unsupported | parse_error | unavailable | ai_clips


_REJECT_REASONS = frozenset(
    {"not_subscription", "unclear", "unsupported", "ai_clips", "need_login"}
)

_CLIPS_MARKERS = (
    "нарезк",
    "клип",
    "ai clip",
    "ai-клип",
    "highlight",
    "интересн момент",
    "интересных момент",
)
_COVER_MARKERS = (
    "обложк",
    "аватар",
    "баннер",
    "cover",
    "avatar",
    "banner",
)
_VAGUE_WIZARD_REPLIES = frozenset(
    {
        "давай",
        "да",
        "ок",
        "окей",
        "хорошо",
        "ага",
        "yes",
        "ok",
        "okay",
        "go",
        "sure",
    }
)
_TEMPLATE_ALIASES = (
    ("<ник>", "{username}"),
    ("<никнейм>", "{username}"),
    ("<username>", "{username}"),
    ("<название стрима>", "{name}"),
    ("<название>", "{name}"),
    ("<категория стрима>", "{game}"),
    ("<категория>", "{game}"),
    ("<игра>", "{game}"),
    ("{title}", "{name}"),
    ("{stream_title}", "{name}"),
    ("{category}", "{game}"),
)


def _strip_code_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def looks_like_ai_clips_request(user_text: str) -> bool:
    text = (user_text or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in _CLIPS_MARKERS)


def looks_like_cover_request(user_text: str) -> bool:
    text = (user_text or "").strip().lower()
    if not text:
        return False
    return any(marker in text for marker in _COVER_MARKERS)


def looks_like_vague_wizard_reply(user_text: str) -> bool:
    text = re.sub(r"[.!?…]+$", "", (user_text or "").strip().lower())
    return text in _VAGUE_WIZARD_REPLIES


def normalize_alert_template(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    for src, dst in _TEMPLATE_ALIASES:
        text = text.replace(src, dst)
        text = text.replace(src.upper(), dst)
    from twitch import normalize_template_html

    return normalize_template_html(text)[:1000]


def _parse_dest(dest_raw: Any) -> str:
    if dest_raw is None or dest_raw == "":
        return "dm"
    dest = str(dest_raw).strip().lower()
    if dest in ("private", "ls", "dm", "личка", "лс", "тг", "telegram"):
        dest = "dm"
    elif dest in ("group", "группы", "группа", "chat"):
        dest = "group"
    elif dest in ("channel", "канал"):
        dest = "channel"
    if dest not in ALLOWED_DEST:
        dest = "dm"
    return dest


def _parse_advanced(adv_raw: Any) -> list[str]:
    advanced: list[str] = []
    if isinstance(adv_raw, list):
        for item in adv_raw:
            key = str(item or "").strip().lower().replace(" ", "_")
            if key in ADVANCED_HINTS and key not in advanced:
                advanced.append(key)
    return advanced


def _need_login_from_data(
    data: dict[str, Any], *, prompt_text: str = ""
) -> IntentNeedLogin | IntentReject:
    alert_type = str(data.get("alert_type") or "live").strip().lower()
    if alert_type not in ALLOWED_ALERT_TYPES:
        alert_type = "live"
    platform = normalize_platform(data.get("platform")) or "twitch"
    if platform not in PLATFORMS:
        platform = "twitch"
    if platform != "twitch":
        alert_type = "live"
    advanced = _parse_advanced(data.get("advanced_requested"))
    cover = "image" in advanced or looks_like_cover_request(prompt_text)
    return IntentNeedLogin(
        alert_type=alert_type,
        dest=_parse_dest(data.get("dest")),
        message_template=normalize_alert_template(data.get("message_template")),
        advanced_requested=advanced,
        platform=platform,
        stream_url=str(data.get("stream_url") or data.get("url") or "").strip()[:500],
        cover_requested=cover,
        prompt_text=(prompt_text or "")[:2000],
    )


def parse_intent_payload(
    raw: str, *, prompt_text: str = ""
) -> SubscriptionIntent | IntentNeedLogin | IntentReject:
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
        if reason not in _REJECT_REASONS:
            reason = "not_subscription"
        if reason == "need_login":
            return _need_login_from_data(data, prompt_text=prompt_text)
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
    login_ok = False
    if platform == "twitch":
        login = login.lower()
        login_ok = bool(login and re.fullmatch(r"[a-z0-9_]{3,25}", login))
    else:
        if not login and parsed_channel is not None:
            login = parsed_channel.channel_id
        login_ok = bool(login and re.fullmatch(r"[\w.\-]{2,64}", login, re.UNICODE))
        if login_ok and alert_type != "live":
            return IntentReject("unsupported")
    if not login_ok:
        return _need_login_from_data(data, prompt_text=prompt_text)

    return SubscriptionIntent(
        alert_type=alert_type,
        twitch_login=login,
        dest=_parse_dest(data.get("dest")),
        message_template=normalize_alert_template(data.get("message_template")),
        advanced_requested=_parse_advanced(data.get("advanced_requested")),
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


def merge_login_intent(
    login_intent: SubscriptionIntent, pending: IntentNeedLogin
) -> SubscriptionIntent:
    """Keep the earlier template/style; take channel identity from the login turn."""
    advanced = list(pending.advanced_requested)
    for key in login_intent.advanced_requested:
        if key not in advanced:
            advanced.append(key)
    return SubscriptionIntent(
        alert_type=pending.alert_type or login_intent.alert_type,
        twitch_login=login_intent.twitch_login,
        dest=pending.dest or login_intent.dest,
        message_template=pending.message_template or login_intent.message_template,
        advanced_requested=advanced,
        platform=login_intent.platform or pending.platform,
        stream_url=login_intent.stream_url or pending.stream_url,
    )


def need_login_to_dict(draft: IntentNeedLogin) -> dict[str, Any]:
    return {
        "alert_type": draft.alert_type,
        "dest": draft.dest,
        "message_template": draft.message_template,
        "advanced_requested": list(draft.advanced_requested),
        "platform": draft.platform,
        "stream_url": draft.stream_url,
        "cover_requested": bool(draft.cover_requested),
        "prompt_text": draft.prompt_text,
    }


def need_login_from_dict(data: dict[str, Any] | None) -> IntentNeedLogin | None:
    if not isinstance(data, dict):
        return None
    parsed = _need_login_from_data(data, prompt_text=str(data.get("prompt_text") or ""))
    if not isinstance(parsed, IntentNeedLogin):
        return None
    cover = bool(data.get("cover_requested")) or parsed.cover_requested
    if cover == parsed.cover_requested:
        return parsed
    return IntentNeedLogin(
        alert_type=parsed.alert_type,
        dest=parsed.dest,
        message_template=parsed.message_template,
        advanced_requested=list(parsed.advanced_requested),
        platform=parsed.platform,
        stream_url=parsed.stream_url,
        cover_requested=cover,
        prompt_text=parsed.prompt_text,
    )


def extract_subscription_intent(
    user_text: str, *, allow_bare: bool = True
) -> SubscriptionIntent | IntentNeedLogin | IntentReject:
    """Call Groq; map any failure / off-topic to IntentReject (no model prose)."""
    text = (user_text or "").strip()
    if not text:
        return IntentReject("unclear")
    if len(text) > 2000:
        text = text[:2000]
    if looks_like_ai_clips_request(text):
        return IntentReject("ai_clips")
    if allow_bare and looks_like_vague_wizard_reply(text):
        return IntentNeedLogin(prompt_text=text)
    if allow_bare:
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
            max_tokens=500,
            json_mode=True,
        )
    except GroqUnavailable:
        return IntentReject("unavailable")
    except Exception:
        logger.exception("ai_subscription groq failed")
        return IntentReject("unavailable")
    parsed = parse_intent_payload(raw, prompt_text=text)
    if isinstance(parsed, IntentReject) and parsed.reason in (
        "unclear",
        "not_subscription",
    ):
        if looks_like_ai_clips_request(text):
            return IntentReject("ai_clips")
    if isinstance(parsed, IntentNeedLogin) and looks_like_cover_request(text):
        if not parsed.cover_requested:
            return IntentNeedLogin(
                alert_type=parsed.alert_type,
                dest=parsed.dest,
                message_template=parsed.message_template,
                advanced_requested=list(parsed.advanced_requested),
                platform=parsed.platform,
                stream_url=parsed.stream_url,
                cover_requested=True,
                prompt_text=parsed.prompt_text or text,
            )
    return parsed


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
