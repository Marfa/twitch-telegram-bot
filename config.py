from __future__ import annotations

import os
from pathlib import Path

from dotenv_loader import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required env var: {name}")
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
# polling (local default) | webhook (prod ZDT / blue-green).
TELEGRAM_MODE = (os.getenv("TELEGRAM_MODE") or "polling").strip().lower()
# Bot API secret_token for webhook; empty → derived from TELEGRAM_BOT_TOKEN (prod must set).
TELEGRAM_WEBHOOK_SECRET = (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()
# active (jobs + delivery) | standby (HTTP/webhook only; no Helix/JobQueue work).
BOT_ROLE = (os.getenv("BOT_ROLE") or "active").strip().lower()
BOT_COLOR = (os.getenv("BOT_COLOR") or "").strip().lower()
# HMAC key for Mini App URL tokens (t=). Empty → derived fallback to TELEGRAM_BOT_TOKEN.
WEBAPP_TOKEN_KEY = (os.getenv("WEBAPP_TOKEN_KEY") or "").strip()
TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "")
TWITCH_CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))
# Schedule reminders need one Helix call per channel; poll slower than live checks.
SCHEDULE_CHECK_INTERVAL = int(os.getenv("SCHEDULE_CHECK_INTERVAL", "180"))
MAX_SUBSCRIPTIONS_PER_OWNER = int(os.getenv("MAX_SUBSCRIPTIONS_PER_OWNER", "25"))
# Product kill switches. Default off in source (OSS / local): Premium + Help unlock
# all paid features; Partner is fully unavailable. Set to 1 on VPS for production.
ENABLE_PREMIUM = _env_bool("ENABLE_PREMIUM", False)
ENABLE_HELP = _env_bool("ENABLE_HELP", False)
ENABLE_PARTNER = _env_bool("ENABLE_PARTNER", False)
PREMIUM_FREE_ACTIVE_LIMIT = int(os.getenv("PREMIUM_FREE_ACTIVE_LIMIT", "5"))
PREMIUM_STARS_AMOUNT = int(os.getenv("PREMIUM_STARS_AMOUNT", "100"))
PREMIUM_STARS_YEAR = int(os.getenv("PREMIUM_STARS_YEAR", "1000"))
PREMIUM_STARS_LIFETIME = int(os.getenv("PREMIUM_STARS_LIFETIME", "2000"))
PREMIUM_STARS_FEATURE = int(os.getenv("PREMIUM_STARS_FEATURE", "20"))
PREMIUM_CHANNEL_STARS = int(os.getenv("PREMIUM_CHANNEL_STARS", "300"))
PREMIUM_TRIAL_DAYS = int(os.getenv("PREMIUM_TRIAL_DAYS", "7"))
PREMIUM_SUBSCRIPTION_PERIOD = int(os.getenv("PREMIUM_SUBSCRIPTION_PERIOD", "2592000"))
PREMIUM_YEAR_SECONDS = int(os.getenv("PREMIUM_YEAR_SECONDS", str(365 * 24 * 3600)))
PREMIUM_TWITCH_LOGIN = (os.getenv("PREMIUM_TWITCH_LOGIN", "marfapr") or "marfapr").strip().lower()
_free_chat = os.getenv("FREE_CHAT_ID", "-1002155969539").strip()
FREE_CHAT_ID: int | None = int(_free_chat) if _free_chat else None
REFERRAL_COMMISSION_PERCENT = int(os.getenv("REFERRAL_COMMISSION_PERCENT", "10"))
REFERRAL_WITHDRAW_MIN_STARS = int(os.getenv("REFERRAL_WITHDRAW_MIN_STARS", "500"))
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "data/bot.db"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip() or None
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")


def paid_features_free() -> bool:
    """True when Premium and/or Help is off — all paid capabilities unlocked."""
    return not ENABLE_PREMIUM or not ENABLE_HELP


def show_premium_ui() -> bool:
    """Premium shop/button only when monetization is fully on."""
    return ENABLE_PREMIUM and ENABLE_HELP


def show_help_button() -> bool:
    return ENABLE_HELP


def show_partner_ui() -> bool:
    return ENABLE_PARTNER


def twitch_oauth_redirect_uri() -> str:
    if not PUBLIC_BASE_URL:
        return ""
    return f"{PUBLIC_BASE_URL}/oauth/twitch/callback"


# DonationAlerts OAuth app (https://www.donationalerts.com/application/clients)
DONATIONALERTS_CLIENT_ID = os.getenv("DONATIONALERTS_CLIENT_ID", "").strip()
DONATIONALERTS_CLIENT_SECRET = os.getenv("DONATIONALERTS_CLIENT_SECRET", "").strip()


def twitch_eventsub_callback_url() -> str:
    if not PUBLIC_BASE_URL:
        return ""
    return f"{PUBLIC_BASE_URL}/hooks/eventsub"


def telegram_webhook_url() -> str:
    if not PUBLIC_BASE_URL:
        return ""
    return f"{PUBLIC_BASE_URL}/telegram/webhook"


def telegram_webhook_secret() -> str:
    """Secret for X-Telegram-Bot-Api-Secret-Token (1–256 chars)."""
    if TELEGRAM_WEBHOOK_SECRET:
        return TELEGRAM_WEBHOOK_SECRET
    # Deterministic fallback so local webhook tests work without a dedicated secret.
    import hashlib

    raw = hashlib.sha256(f"tg-wh:{TELEGRAM_BOT_TOKEN}".encode()).hexdigest()
    return raw[:64]


def bot_leader_color_path() -> Path:
    return Path(DATABASE_PATH).resolve().parent / "bot_leader_color"


def is_job_leader() -> bool:
    """True when this color should run JobQueue / Helix work.

    Blue/green: deploy writes ``/data/bot_leader_color`` after nginx flip.
    ``BOT_ROLE=standby`` always loses (legacy / forced standby).
    Missing leader file → treat as leader (single-instance / first boot).
    """
    if BOT_ROLE == "standby":
        return False
    path = bot_leader_color_path()
    try:
        leader = path.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return True
    if not leader:
        return True
    if not BOT_COLOR:
        return True
    return leader == BOT_COLOR


def is_bot_active() -> bool:
    """Back-compat alias: may run background jobs."""
    return is_job_leader()


def is_telegram_webhook_mode() -> bool:
    return TELEGRAM_MODE == "webhook"


def parse_admin_user_ids(raw: str | None = None) -> frozenset[int]:
    source = os.getenv("ADMIN_USER_IDS", "") if raw is None else raw
    ids: list[int] = []
    for part in source.split(","):
        part = part.strip()
        if not part:
            continue
        ids.append(int(part))
    return frozenset(ids)


ADMIN_USER_IDS = parse_admin_user_ids()
# Delete all rows for a user this many days after they block the bot (clock resets on re-block).
BLOCKED_USER_RETENTION_DAYS = int(os.getenv("BLOCKED_USER_RETENTION_DAYS", "365"))
# Delete users with no inbound interaction for this many days (blocked or not).
INACTIVE_USER_RETENTION_DAYS = int(os.getenv("INACTIVE_USER_RETENTION_DAYS", "365"))
# Periodic purge for append-only / log-like tables (see Database.purge_stale_log_tables).
FOLLOW_MONITOR_EVENTS_RETENTION_DAYS = int(
    os.getenv("FOLLOW_MONITOR_EVENTS_RETENTION_DAYS", "90")
)
DROP_SEEN_RETENTION_DAYS = int(os.getenv("DROP_SEEN_RETENTION_DAYS", "90"))
CHAT_SEND_DAILY_RETENTION_DAYS = int(os.getenv("CHAT_SEND_DAILY_RETENTION_DAYS", "14"))
# Ops-only log of group/channel alert deliveries (not shown in user alert history).
ALERT_DELIVERY_LOG_DAYS = int(os.getenv("ALERT_DELIVERY_LOG_DAYS", "30"))
# Ops-only AI subscription wizard prompts (free text) for intent analysis.
AI_SUBSCRIPTION_LOG_DAYS = int(os.getenv("AI_SUBSCRIPTION_LOG_DAYS", "30"))
DEEPL_API_KEY = os.getenv("DEEPL_API_KEY", "").strip()
# Optional: Groq Whisper + LLM for AI-clips emotion/game scoring on peaks.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
# Optional: BotHub AI alert covers (Flash Lite by default). Prefer Eco key. Skip if unset.
BOTHUB_API_KEY = os.getenv("BOTHUB_API_KEY", "").strip()
BOTHUB_BASE_URL = (
    os.getenv("BOTHUB_BASE_URL", "").strip() or "https://bothub.chat/api/v2/openai/v1"
).rstrip("/")
BOTHUB_IMAGE_MODEL = (
    os.getenv("BOTHUB_IMAGE_MODEL", "").strip() or "gemini-3.1-flash-lite-image"
)
# Cheaper image model when primary hits NOT_ENOUGH_TOKENS / CAPS (empty = no fallback).
BOTHUB_IMAGE_MODEL_FALLBACK = (
    os.getenv("BOTHUB_IMAGE_MODEL_FALLBACK", "").strip() or "gemini-2.5-flash-image"
)
# Optional: IsThereAnyDeal API key for game giveaways (https://isthereanydeal.com/apps/register/)
ISTHEREANYDEAL_API_KEY = os.getenv("ISTHEREANYDEAL_API_KEY", "").strip()
# Optional: GaugeDB Developer API (Steam prices / players). Docs: https://gaugedb.com/developers/docs
GAUGEDB_API_KEY = os.getenv("GAUGEDB_API_KEY", "").strip()
GAUGEDB_BASE_URL = (
    os.getenv("GAUGEDB_BASE_URL", "").strip() or "https://gaugedb.com/api/v1"
).rstrip("/")
# Fallback Steam store country when user lang is unknown (gaugedb.default_country).
# Prefer leaving empty: ru→RU, uk→UA, it→IT, en→US.
GAUGEDB_DEFAULT_COUNTRY = os.getenv("GAUGEDB_DEFAULT_COUNTRY", "").strip().upper()
# Optional: YouTube Data API v3 key — multistream live checks for YouTube channels.
# Create at https://console.cloud.google.com/ (enable YouTube Data API v3 → API key).
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
# Optional: Oriane profile cards for TikTok alerts (and YouTube fallback).
# https://www.oriane.xyz/api — Bearer key from the Oriane billing API tab.
ORIANE_API_KEY = os.getenv("ORIANE_API_KEY", "").strip()
# Optional: Kick Public API app. Server uses client_credentials.
# https://docs.kick.com/getting-started/kick-apps-setup
KICK_CLIENT_ID = os.getenv("KICK_CLIENT_ID", "").strip()
KICK_CLIENT_SECRET = os.getenv("KICK_CLIENT_SECRET", "").strip()
# Optional: VK Video Live DevAPI app. Server uses client_credentials.
# https://dev.live.vkvideo.ru/docs/main/authorization
VKVIDEO_CLIENT_ID = os.getenv("VKVIDEO_CLIENT_ID", "").strip()
VKVIDEO_CLIENT_SECRET = os.getenv("VKVIDEO_CLIENT_SECRET", "").strip()
# search.list has its own daily bucket (default 100 calls). Live polls use
# playlistItems.list + videos.list; this cap covers custom-URL resolve and the
# one search that finds a live older than the uploads page. Raise after a quota increase.
YOUTUBE_SEARCH_CALLS_PER_DAY = int(os.getenv("YOUTUBE_SEARCH_CALLS_PER_DAY", "90"))
# Shared daily units for channels/playlistItems/videos. Default leaves margin
# under the usual 10,000-unit project quota.
YOUTUBE_DATA_UNITS_PER_DAY = int(os.getenv("YOUTUBE_DATA_UNITS_PER_DAY", "9000"))
# Optional: FACEIT Data API server key (App Studio → API Keys).
# https://developers.faceit.com/start/intro
FACEIT_API_KEY = os.getenv("FACEIT_API_KEY", "").strip()
# Hard kill switch — ship dark until App Studio key + launch. Env override for local tests.
FACEIT_FEATURE_ENABLED = os.getenv("FACEIT_FEATURE_ENABLED", "0").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# Optional: KnockAds in-bot ads (private chats). Empty key = off.
# https://knockads.com/ — Authorization Bearer only; never send TELEGRAM_BOT_TOKEN.
KNOCKADS_API_KEY = os.getenv("KNOCKADS_API_KEY", "").strip()
KNOCKADS_BLOCK_ID = os.getenv("KNOCKADS_BLOCK_ID", "").strip()
# Default on when key+block are set; set 0 to pause without removing secrets.
KNOCKADS_ENABLED = os.getenv("KNOCKADS_ENABLED", "1").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# How often to refresh stream preview photo / video MP4 while live (seconds).
STREAM_PREVIEW_REFRESH_SECONDS = int(os.getenv("STREAM_PREVIEW_REFRESH_SECONDS", "1800"))
BOT_VERSION = (os.getenv("BOT_VERSION") or "dev").strip() or "dev"
POSTHOG_API_KEY = os.getenv("POSTHOG_API_KEY", "").strip()
# US default; EU projects: https://eu.i.posthog.com
POSTHOG_HOST = (
    os.getenv("POSTHOG_HOST", "").strip() or "https://us.i.posthog.com"
).rstrip("/")
# Shared secret for PostHog → bot Issue alerts (Bearer / query). Empty = endpoint off.
POSTHOG_ISSUE_WEBHOOK_SECRET = os.getenv("POSTHOG_ISSUE_WEBHOOK_SECRET", "").strip()
# Hostkey InvAPI API-key login notifications → Telegram admins
# (POST /hooks/hostkey-login?token=… — Hostkey has no custom auth headers)
HOSTKEY_LOGIN_WEBHOOK_SECRET = os.getenv("HOSTKEY_LOGIN_WEBHOOK_SECRET", "").strip()
# Personal API key for polling Inbox reports API. Empty = polling off.
POSTHOG_PERSONAL_API_KEY = os.getenv("POSTHOG_API_KEY_PERSONAL", "").strip()
POSTHOG_PROJECT_ID = os.getenv("POSTHOG_PROJECT_ID", "554824").strip()
# Traces: OTLP span export (same key/host as logs). Ratio 1.0 = every trace.
TRACES_SAMPLE_RATIO = _env_float("TRACES_SAMPLE_RATIO", 1.0)
# Empty = {POSTHOG_HOST}/i/v1/traces
TRACES_OTLP_ENDPOINT = (
    os.getenv("TRACES_OTLP_ENDPOINT", "").strip() or f"{POSTHOG_HOST}/i/v1/traces"
)
# VK API version for wall autoposting (the user community token is stored per subscription).
VK_API_VERSION = os.getenv("VK_API_VERSION", "5.199").strip() or "5.199"
# Optional: MAX Messenger bot token (platform-api2.max.ru).
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
# Dedicated egress proxy for ALL MAX traffic (http/https/socks5h URL, may
# carry credentials — never logged). MAX sees only this proxy's IP.
# Empty/invalid = MAX outbound disabled entirely (fail closed, no direct
# connection from the VPS to MAX). See max_api.py.
MAX_PROXY_URL = os.getenv("MAX_PROXY_URL", "").strip()
# Opt-in alternative when MAX_PROXY_URL is empty: auto-pick free public
# proxies (probe against MAX, cache the fastest, rotate on failure).
# Untrusted/short-lived — see max_api.py. 1 = on.
MAX_PROXY_AUTOPICK = _env_bool("MAX_PROXY_AUTOPICK", False)
# Optional dedicated inbound callback for MAX updates (full https URL, e.g. a
# Cloudflare-proxied host / Worker relay that forwards to
# {PUBLIC_BASE_URL}/hooks/max/updates). MAX then learns only that relay
# host, not the main site origin. Empty = {PUBLIC_BASE_URL}/hooks/max/updates.
MAX_WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "").strip().rstrip("/")
# Secret for Max → us updates webhook (X-Max-Bot-Api-Secret); charset A–Z a–z 0–9 _ -
MAX_UPDATES_SECRET = os.getenv("MAX_UPDATES_SECRET", "").strip()
# Public username / deep link for the Max bot (no @).
MAX_BOT_USERNAME = (
    os.getenv("MAX_BOT_USERNAME", "").strip().lstrip("@") or "id760403963548_bot"
)
# Official Max channel for admin posts + welcome link (public slug, no @).
MAX_CHANNEL_LINK = (
    os.getenv("MAX_CHANNEL_LINK", "").strip().lstrip("@") or "channel_twitchbot"
)
# Optional numeric chat_id override (from bot_added / GET /chats/{link}).
# Empty = resolve via MAX_CHANNEL_LINK at send time.
_MAX_CHANNEL_CHAT_ID_RAW = os.getenv("MAX_CHANNEL_CHAT_ID", "").strip()
try:
    MAX_CHANNEL_CHAT_ID = int(_MAX_CHANNEL_CHAT_ID_RAW) if _MAX_CHANNEL_CHAT_ID_RAW else 0
except ValueError:
    MAX_CHANNEL_CHAT_ID = 0
# Telegram bot username for Max onboarding deep links (no @).
TELEGRAM_BOT_USERNAME = (
    os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@") or "twitchbot_game"
)
# Optional egress proxy for TikTok live checks, e.g. http://user:pass@host:port.
# TikTok 403-blocks datacenter VPS IPs; only this one API call goes through the
# proxy. Empty = direct connection (fine from residential IPs).
TIKTOK_PROXY_URL = os.getenv("TIKTOK_PROXY_URL", "").strip()


def validate() -> None:
    _require("TELEGRAM_BOT_TOKEN")
    _require("TWITCH_CLIENT_ID")
    _require("TWITCH_CLIENT_SECRET")
