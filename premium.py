"""Premium entitlement: full plan, trial, per-feature Stars, Twitch, free-chat."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from config import (
    ENABLE_PARTNER,
    FREE_CHAT_ID,
    PREMIUM_CHANNEL_STARS,
    PREMIUM_FREE_ACTIVE_LIMIT,
    PREMIUM_STARS_AMOUNT,
    PREMIUM_STARS_FEATURE,
    PREMIUM_STARS_LIFETIME,
    PREMIUM_STARS_YEAR,
    PREMIUM_SUBSCRIPTION_PERIOD,
    PREMIUM_TRIAL_DAYS,
    PREMIUM_TWITCH_LOGIN,
    PREMIUM_YEAR_SECONDS,
    paid_features_free,
)

if TYPE_CHECKING:
    from telegram import Bot

    from db import Database
    from twitch import TwitchClient

logger = logging.getLogger(__name__)

PREMIUM_INVOICE_PREFIX = "premium:"

FEATURE_IDS: tuple[str, ...] = (
    "extra_alerts",
    "alert_types",
    "twitch_sync",
    "advanced_mode",
    "schedule_publish",
    "alert_history",
    "deleted_subscriptions_cart",
    "follow_monitor",
    "ai_clips",
    "channel_stats",
    "vod_proxy",
)

# Wizard steps bundled into advanced_mode (legacy à la carte ids still honored).
ADVANCED_MODE_FEATURE_IDS: frozenset[str] = frozenset(
    {
        "advanced_mode",
        "ignore_keywords",
        "category_filter",
        "delay",
        "repeat",
        "delete_prev",
        "pin_message",
        "custom_buttons",
        "stream_video_preview",
        "ai_image",
        "schedule_cancel",
        "multistream",
    }
)
_LEGACY_ADVANCED_FEATURE_IDS: tuple[str, ...] = (
    "ignore_keywords",
    "delay",
    "repeat",
    "delete_prev",
)

# DM alert history retention shown to the user (storage keeps the premium window).
ALERT_HISTORY_FREE_DAYS = 7
ALERT_HISTORY_PREMIUM_DAYS = 60

# Deleted subscriptions "cart" retention.
DELETED_SUBSCRIPTIONS_CART_FREE_DAYS = 10
DELETED_SUBSCRIPTIONS_CART_PREMIUM_DAYS = 30
DELETED_SUBSCRIPTIONS_CART_MAX_DAYS = DELETED_SUBSCRIPTIONS_CART_PREMIUM_DAYS

_FEATURE_LABEL_KEYS = {
    "extra_alerts": "premium_feat_extra_alerts",
    "alert_types": "premium_feat_alert_types",
    "twitch_sync": "premium_feat_twitch_sync",
    "advanced_mode": "premium_feat_advanced_mode",
    "ignore_keywords": "premium_feat_ignore_keywords",
    "category_filter": "premium_feat_category_filter",
    "delay": "premium_feat_delay",
    "repeat": "premium_feat_repeat",
    "delete_prev": "premium_feat_delete_prev",
    "pin_message": "premium_feat_pin_message",
    "custom_buttons": "premium_feat_custom_buttons",
    "stream_video_preview": "premium_feat_stream_video_preview",
    "ai_image": "premium_feat_ai_image",
    "schedule_cancel": "premium_feat_schedule_cancel",
    "multistream": "premium_feat_multistream",
    "schedule_publish": "premium_feat_schedule_publish",
    "alert_history": "premium_feat_alert_history",
    "deleted_subscriptions_cart": "premium_feat_deleted_subscriptions_cart",
    "follow_monitor": "premium_feat_follow_monitor",
    "ai_clips": "premium_feat_ai_clips",
    "channel_stats": "premium_feat_channel_stats",
    "vod_proxy": "premium_feat_vod_proxy",
}

def deleted_subscriptions_cart_days(db: "Database", user_id: int) -> int:
    """10 days for free, 30 days if feature (or full plan) is active."""
    ensure_trial_expired(db, user_id)
    # Full plan also satisfies has_feature_sync(), so users get 30 days.
    return (
        DELETED_SUBSCRIPTIONS_CART_PREMIUM_DAYS
        if has_feature_sync(db, user_id, "deleted_subscriptions_cart")
        else DELETED_SUBSCRIPTIONS_CART_FREE_DAYS
    )


def chat_daily_send_limit(db: "Database", user_id: int) -> int | None:
    """None = unlimited (stream chat is free for everyone)."""
    return None


def is_promo_channel(login: str | None, db: "Database | None" = None) -> bool:
    """Config PREMIUM_TWITCH_LOGIN and paid streamer channels are always Premium."""
    if not login:
        return False
    key = str(login).strip().lower()
    if key == twitch_channel_login():
        return True
    if db is None:
        return False
    return db.is_premium_channel_login(key)


def list_promo_channel_logins(db: "Database") -> list[str]:
    """Config channel + paid premium channels (unique, lowercased)."""
    out = [twitch_channel_login()]
    for login in db.list_premium_channel_logins():
        if login and login not in out:
            out.append(login)
    return out


def chat_send_unlimited(
    db: "Database", user_id: int, *, broadcaster_login: str | None = None
) -> bool:
    """True — Mini App chat sends are free / unlimited for everyone."""
    return True


@dataclass(frozen=True)
class PremiumStatus:
    permanent: bool
    stars_until: int  # unix; 0 if none
    stars_charge_id: str
    stars_canceled: bool
    twitch_active: bool
    twitch_user_id: str
    trial_until: int = 0
    trial_used: bool = False
    features: dict[str, int] = field(default_factory=dict)
    feature_charges: dict[str, str] = field(default_factory=dict)
    feature_canceled: dict[str, bool] = field(default_factory=dict)
    stars_grace_until: int = 0

    @property
    def stars_paid_active(self) -> bool:
        return self.stars_until > int(time.time())

    @property
    def in_stars_grace(self) -> bool:
        now = int(time.time())
        return self.stars_grace_until > now and self.stars_until <= now

    @property
    def stars_active(self) -> bool:
        now = int(time.time())
        return self.stars_until > now or self.stars_grace_until > now

    @property
    def trial_active(self) -> bool:
        return self.trial_until > int(time.time())

    @property
    def has_full_plan(self) -> bool:
        """Month/year/life/trial/Twitch — unlocks every feature."""
        return (
            self.permanent
            or self.stars_active
            or self.twitch_active
            or self.trial_active
        )

    @property
    def has_active_features(self) -> bool:
        now = int(time.time())
        return any(int(u) > now for u in self.features.values())

    @property
    def is_premium(self) -> bool:
        """Full plan or any paid à la carte feature."""
        return self.has_full_plan or self.has_active_features

    def feature_until(self, feature_id: str) -> int:
        return int(self.features.get(feature_id) or 0)

    def feature_active(self, feature_id: str) -> bool:
        return self.feature_until(feature_id) > int(time.time())

    def feature_charge_id(self, feature_id: str) -> str:
        return self.feature_charges.get(feature_id) or ""

    def is_feature_canceled(self, feature_id: str) -> bool:
        return bool(self.feature_canceled.get(feature_id))

    def feature_cancelable(self, feature_id: str) -> bool:
        return (
            self.feature_active(feature_id)
            and not self.is_feature_canceled(feature_id)
            and bool(self.feature_charge_id(feature_id))
        )


def parse_premium_features_blob(
    raw: str | dict | None,
) -> tuple[dict[str, int], dict[str, str], dict[str, bool]]:
    """Support `{fid: until}` and `{fid: {until, charge_id, canceled}}`."""
    features: dict[str, int] = {}
    charges: dict[str, str] = {}
    canceled: dict[str, bool] = {}
    if not raw:
        return features, charges, canceled
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return features, charges, canceled
    if not isinstance(data, dict):
        return features, charges, canceled
    for key, val in data.items():
        fid = str(key)
        if isinstance(val, dict):
            try:
                features[fid] = int(val.get("until") or 0)
            except (TypeError, ValueError):
                features[fid] = 0
            cid = str(val.get("charge_id") or "")
            if cid:
                charges[fid] = cid
            if val.get("canceled"):
                canceled[fid] = True
        else:
            try:
                features[fid] = int(val)
            except (TypeError, ValueError):
                features[fid] = 0
    return features, charges, canceled


def dump_premium_features_blob(
    features: dict[str, int],
    charges: dict[str, str] | None = None,
    canceled: dict[str, bool] | None = None,
) -> str:
    charges = charges or {}
    canceled = canceled or {}
    out: dict[str, Any] = {}
    for fid, until in features.items():
        cid = charges.get(fid) or ""
        is_canceled = bool(canceled.get(fid))
        if cid or is_canceled:
            entry: dict[str, Any] = {"until": int(until)}
            if cid:
                entry["charge_id"] = cid
            if is_canceled:
                entry["canceled"] = True
            out[fid] = entry
        else:
            out[fid] = int(until)
    return json.dumps(out, ensure_ascii=False)


def feature_label_key(feature_id: str) -> str:
    return _FEATURE_LABEL_KEYS.get(feature_id, feature_id)


def feature_desc_key(feature_id: str) -> str:
    """i18n key for à la carte feature description (1–2 sentences)."""
    return f"{feature_label_key(feature_id)}_desc"


def premium_feature_in_unreleased_beta(premium_feature_id: str) -> bool:
    """True while a beta manifest entry still gates this Premium id (alpha/beta)."""
    import beta as beta_features

    if not premium_feature_id:
        return False
    for feat in beta_features.list_features(stages=frozenset({"alpha", "beta"})):
        if feat.premium_feature_id == premium_feature_id:
            return True
    return False


def purchasable_feature_ids() -> tuple[str, ...]:
    """FEATURE_IDS visible in à la carte Stars purchase (hides unreleased betas)."""
    return tuple(
        fid for fid in FEATURE_IDS if not premium_feature_in_unreleased_beta(fid)
    )


def is_lucky_charge(charge_id: str | None) -> bool:
    """True for synthetic lucky/promo Stars charge ids (not Telegram renewals)."""
    return str(charge_id or "").startswith("lucky:")


def user_has_delivered_alert(db: "Database", user_id: int) -> bool:
    """True when the user has received at least one delivered alert."""
    hist = getattr(db, "list_alert_history", None)
    if not callable(hist):
        return False
    try:
        return bool(hist(int(user_id), limit=1) or [])
    except TypeError:
        return bool(hist(int(user_id)) or [])


# Gate / browse tokens → purchasable FEATURE_IDS (à la carte invoice).
_INTENT_FEATURE_ALIASES: dict[str, str] = {
    "alert_type": "alert_types",
    "alert_types": "alert_types",
    "active_limit": "extra_alerts",
    "extra_alerts": "extra_alerts",
    "sync": "twitch_sync",
    "twitch_sync": "twitch_sync",
    "advanced_mode": "advanced_mode",
    "advanced_options": "advanced_mode",
    "schedule_publish": "schedule_publish",
    "alert_history": "alert_history",
    "deleted_subscriptions_cart": "deleted_subscriptions_cart",
    "follow_monitor": "follow_monitor",
    "ai_clips": "ai_clips",
    "channel_stats": "channel_stats",
    "channel_stats_oauth": "channel_stats",
    "vod_proxy": "vod_proxy",
}


def intent_feature_to_purchasable(feature: str | None) -> str | None:
    """Map gate/browse feature token to a purchasable FEATURE_IDS id."""
    raw = str(feature or "").strip()
    if not raw:
        return None
    if raw in ADVANCED_MODE_FEATURE_IDS:
        mapped = "advanced_mode"
    else:
        mapped = _INTENT_FEATURE_ALIASES.get(raw, raw)
    if mapped in purchasable_feature_ids():
        return mapped
    return None


PAY_ABANDON_REMIND_SECONDS = 24 * 3600


def invoice_payload(
    user_id: int,
    kind: str = "month",
    features: list[str] | None = None,
    *,
    twitch_user_id: str = "",
    twitch_login: str = "",
) -> str:
    if kind == "feat":
        allowed = set(purchasable_feature_ids())
        ids = ",".join(f for f in (features or []) if f in allowed)
        return f"{PREMIUM_INVOICE_PREFIX}feat:{user_id}:{ids}"
    if kind == "channel":
        tid = str(twitch_user_id or "").strip()
        login = str(twitch_login or "").strip().lower()
        return f"{PREMIUM_INVOICE_PREFIX}channel:{user_id}:{tid}:{login}"
    if kind in ("month", "year", "life", "gift_month", "gift_year", "gift_life"):
        return f"{PREMIUM_INVOICE_PREFIX}{kind}:{user_id}"
    # legacy: premium:{uid}
    return f"{PREMIUM_INVOICE_PREFIX}{user_id}"


_INVOICE_ATTR_MAX_BYTES = 128


def _invoice_attr_token(value: str) -> str:
    """Keep attribution tokens payload-safe (alnum + underscore)."""
    return "".join(c for c in str(value or "").strip() if c.isalnum() or c == "_")[:40]


def attach_invoice_attribution(
    payload: str, source: str = "", feature: str = ""
) -> str:
    """Bake pay-source into invoice payload so it survives bot restarts."""
    src = _invoice_attr_token(source)
    if not src or "|" in payload:
        return payload
    feat = _invoice_attr_token(feature)
    suffix = f"|{src}" + (f"|{feat}" if feat else "")
    out = f"{payload}{suffix}"
    if len(out.encode("utf-8")) > _INVOICE_ATTR_MAX_BYTES:
        return payload
    return out


def attach_invoice_promo(payload: str, code: str) -> str:
    """Append promo code token (|p:CODE). Safe if attribution already present."""
    token = _invoice_attr_token(code)
    if not token or "|p:" in payload:
        return payload
    out = f"{payload}|p:{token}"
    if len(out.encode("utf-8")) > _INVOICE_ATTR_MAX_BYTES:
        return payload
    return out


def apply_stars_discount(stars: int, percent: int) -> int:
    """Integer percent off; always at least 1 Star."""
    p = max(0, min(100, int(percent or 0)))
    return max(1, int(stars) * (100 - p) // 100)


def promo_excluded_kinds(promo: Any) -> set[str]:
    raw = str(getattr(promo, "excluded_kinds", "") or "")
    return {k.strip().lower() for k in raw.split(",") if k.strip()}


def promo_applies_to_kind(promo: Any, kind: str) -> bool:
    k = str(kind or "").strip().lower()
    if not k:
        return True
    return k not in promo_excluded_kinds(promo)


def has_applicable_promo_for_user(
    db: Database,
    user_id: int,
    kind: str,
    *,
    now: int | None = None,
) -> bool:
    """True when at least one active, unused code applies to this invoice kind."""
    for promo in db.list_active_premium_promo_codes(now=now):
        if not promo_applies_to_kind(promo, kind):
            continue
        if db.has_premium_promo_redemption(promo.code, user_id):
            continue
        return True
    return False


def validate_promo_for_user(
    db: Database,
    user_id: int,
    code: str,
    *,
    kind: str = "",
    now: int | None = None,
) -> tuple[Any | None, str]:
    """Return (promo_row, reason).

    reason: ok | not_found | expired | used | not_yet | kind_blocked
    """
    promo = db.get_premium_promo_code(code)
    if promo is None:
        return None, "not_found"
    ts = int(now if now is not None else time.time())
    if ts < int(promo.valid_from):
        return None, "not_yet"
    if ts > int(promo.valid_until):
        return None, "expired"
    if kind and not promo_applies_to_kind(promo, kind):
        return None, "kind_blocked"
    if db.has_premium_promo_redemption(promo.code, user_id):
        return None, "used"
    return promo, "ok"


@dataclass(frozen=True)
class ParsedInvoice:
    user_id: int
    kind: str  # month | year | life | feat | channel | legacy | gift_*
    features: tuple[str, ...] = ()
    twitch_user_id: str = ""
    twitch_login: str = ""
    source: str = ""
    source_feature: str = ""
    promo_code: str = ""


def _parse_invoice_suffix(rest: str) -> tuple[str, str, str]:
    """Parse |src|feat|p:code tokens after the invoice body."""
    attr_source = ""
    attr_feature = ""
    promo_code = ""
    attr_parts: list[str] = []
    for bit in (rest or "").split("|"):
        if not bit:
            continue
        if bit.startswith("p:"):
            promo_code = _invoice_attr_token(bit[2:])
        else:
            attr_parts.append(bit)
    if attr_parts:
        attr_source = _invoice_attr_token(attr_parts[0])
        if len(attr_parts) > 1:
            attr_feature = _invoice_attr_token(attr_parts[1])
    return attr_source, attr_feature, promo_code


def parse_invoice_payload(payload: str) -> ParsedInvoice | None:
    if not payload.startswith(PREMIUM_INVOICE_PREFIX):
        return None
    raw = payload[len(PREMIUM_INVOICE_PREFIX) :]
    attr_source = ""
    attr_feature = ""
    promo_code = ""
    if "|" in raw:
        raw, _, rest = raw.partition("|")
        attr_source, attr_feature, promo_code = _parse_invoice_suffix(rest)
    if raw.isdigit():
        return ParsedInvoice(
            user_id=int(raw),
            kind="legacy",
            source=attr_source,
            source_feature=attr_feature,
            promo_code=promo_code,
        )
    parts = raw.split(":", 3)
    if len(parts) < 2:
        return None
    kind, uid_s = parts[0], parts[1]
    if not uid_s.isdigit():
        return None
    uid = int(uid_s)
    if kind in ("month", "year", "life", "gift_month", "gift_year", "gift_life"):
        return ParsedInvoice(
            user_id=uid,
            kind=kind,
            source=attr_source,
            source_feature=attr_feature,
            promo_code=promo_code,
        )
    if kind == "feat":
        feat_raw = parts[2] if len(parts) > 2 else ""
        feats = tuple(f for f in feat_raw.split(",") if f in FEATURE_IDS)
        if not feats:
            return None
        return ParsedInvoice(
            user_id=uid,
            kind="feat",
            features=feats,
            source=attr_source,
            source_feature=attr_feature,
            promo_code=promo_code,
        )
    if kind == "channel":
        if len(parts) < 4:
            return None
        tid = str(parts[2] or "").strip()
        login = str(parts[3] or "").strip().lower()
        if not tid or not login:
            return None
        return ParsedInvoice(
            user_id=uid,
            kind="channel",
            twitch_user_id=tid,
            twitch_login=login,
            source=attr_source,
            source_feature=attr_feature,
            promo_code=promo_code,
        )
    return None


GIFT_INVOICE_KINDS = frozenset({"gift_month", "gift_year", "gift_life"})


def gift_plan_kind(invoice_kind: str) -> str | None:
    """Map gift_month → month, etc."""
    if invoice_kind not in GIFT_INVOICE_KINDS:
        return None
    return invoice_kind.removeprefix("gift_")


def get_status(db: Database, user_id: int) -> PremiumStatus:
    return db.get_premium_status(user_id)


def is_purchase_renewal(db: Database, parsed: ParsedInvoice) -> bool:
    """True when the user already had this plan/feature before this payment."""
    st = get_status(db, parsed.user_id)
    if parsed.kind == "feat":
        return any(fid in st.features for fid in parsed.features)
    if parsed.kind in ("month", "year", "legacy"):
        return bool(st.stars_charge_id) or st.stars_until > 0 or st.stars_active
    if parsed.kind == "life":
        return bool(st.permanent)
    if parsed.kind == "channel":
        existing = db.get_premium_channel(parsed.twitch_user_id)
        return existing is not None and (
            existing.is_active() or int(existing.until_unix or 0) > 0
        )
    return False


def is_premium(db: Database, user_id: int) -> bool:
    """DB-backed full Premium (permanent / Stars / Twitch / trial). Prefer has_premium."""
    ensure_trial_expired(db, user_id)
    return get_status(db, user_id).is_premium


# Successful getChatMember only — avoid re-hitting Telegram every check_streams tick.
_FREE_CHAT_CACHE: dict[int, tuple[float, bool]] = {}
_FREE_CHAT_CACHE_TTL_SEC = 300.0
_CHAT_MEMBER_TIMEOUT_SEC = 3.0
# Cap premium-phase Telegram work so check_streams stays under CHECK_INTERVAL.
_EXPIRE_UNENTITLED_BUDGET_SEC = 20.0

# Free Premium via channel/group attribution label.
PREMIUM_LABEL_MIN_MEMBERS = 500
PREMIUM_LABEL_WEEK_DAYS = 7
PREMIUM_LABEL_SITE_URL = "https://twitchbot.games/"
_CHAT_MEMBER_COUNT_CACHE: dict[int, tuple[float, int]] = {}
_CHAT_MEMBER_COUNT_CACHE_TTL_SEC = 300.0
_PREMIUM_LABEL_COND_CACHE: dict[int, tuple[float, bool]] = {}
_PREMIUM_LABEL_COND_CACHE_TTL_SEC = 60.0


async def is_free_chat_member(
    bot: Bot, user_id: int, *, raise_on_timeout: bool = False
) -> bool:
    from telegram.constants import ChatMemberStatus

    if FREE_CHAT_ID is None:
        return False
    hit = _FREE_CHAT_CACHE.get(user_id)
    if hit is not None and time.monotonic() - hit[0] < _FREE_CHAT_CACHE_TTL_SEC:
        return hit[1]
    try:
        member = await asyncio.wait_for(
            bot.get_chat_member(FREE_CHAT_ID, user_id),
            timeout=_CHAT_MEMBER_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        if raise_on_timeout:
            raise
        logger.warning(
            "getChatMember timed out for %s in %s", user_id, FREE_CHAT_ID
        )
        return False
    except Exception:
        logger.exception("getChatMember failed for %s in %s", user_id, FREE_CHAT_ID)
        return False
    status = member.status
    if status == ChatMemberStatus.RESTRICTED:
        ok = bool(getattr(member, "is_member", True))
    else:
        ok = status in {
            ChatMemberStatus.OWNER,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.RESTRICTED,
        }
    _FREE_CHAT_CACHE[user_id] = (time.monotonic(), ok)
    return ok


async def _chat_member_count(bot: Bot, chat_id: int) -> int:
    """Cached getChatMemberCount; 0 on failure."""
    hit = _CHAT_MEMBER_COUNT_CACHE.get(int(chat_id))
    if hit is not None and time.monotonic() - hit[0] < _CHAT_MEMBER_COUNT_CACHE_TTL_SEC:
        return hit[1]
    try:
        count = await asyncio.wait_for(
            bot.get_chat_member_count(int(chat_id)),
            timeout=_CHAT_MEMBER_TIMEOUT_SEC,
        )
        n = int(count or 0)
    except Exception:
        logger.debug(
            "getChatMemberCount failed for %s", chat_id, exc_info=True
        )
        n = 0
    _CHAT_MEMBER_COUNT_CACHE[int(chat_id)] = (time.monotonic(), n)
    return n


def _premium_label_channel_subs(db: "Database", user_id: int) -> list[Any]:
    """Enabled Telegram channel/group subscriptions for the owner."""
    out: list[Any] = []
    for sub in db.get_subscriptions_by_owner(user_id):
        if not sub.enabled or bool(getattr(sub, "is_demo", False)):
            continue
        dest = (getattr(sub, "dest_type", "") or "").strip().lower()
        if dest not in ("channel", "group"):
            continue
        try:
            chat_id = int(getattr(sub, "chat_id", 0) or 0)
        except (TypeError, ValueError):
            continue
        if not chat_id:
            continue
        out.append(sub)
    return out


async def premium_label_conditions_ok(
    bot: Bot, db: "Database", user_id: int, *, use_cache: bool = True
) -> bool:
    """True when owner has an active alert into a ≥500 TG channel/group with a weekly send."""
    from datetime import timedelta

    uid = int(user_id)
    if use_cache:
        hit = _PREMIUM_LABEL_COND_CACHE.get(uid)
        if (
            hit is not None
            and time.monotonic() - hit[0] < _PREMIUM_LABEL_COND_CACHE_TTL_SEC
        ):
            return hit[1]
    subs = _premium_label_channel_subs(db, uid)
    if not subs:
        _PREMIUM_LABEL_COND_CACHE[uid] = (time.monotonic(), False)
        return False
    qualifying_ids: set[int] = set()
    for sub in subs:
        try:
            chat_id = int(sub.chat_id)
            sub_id = int(sub.id)
        except (TypeError, ValueError, AttributeError):
            continue
        if await _chat_member_count(bot, chat_id) >= PREMIUM_LABEL_MIN_MEMBERS:
            qualifying_ids.add(sub_id)
    if not qualifying_ids:
        _PREMIUM_LABEL_COND_CACHE[uid] = (time.monotonic(), False)
        return False
    since = datetime.now(timezone.utc) - timedelta(days=PREMIUM_LABEL_WEEK_DAYS)
    try:
        logs = db.list_alert_delivery_log(owner_id=uid, since=since, limit=500)
    except Exception:
        logger.exception("list_alert_delivery_log failed for label check %s", uid)
        _PREMIUM_LABEL_COND_CACHE[uid] = (time.monotonic(), False)
        return False
    ok = any(
        int(getattr(entry, "subscription_id", 0) or 0) in qualifying_ids
        for entry in (logs or [])
    )
    _PREMIUM_LABEL_COND_CACHE[uid] = (time.monotonic(), ok)
    return ok


async def is_premium_label_entitled(
    bot: Bot, db: "Database", user_id: int, *, raise_on_timeout: bool = False
) -> bool:
    """Opt-in flag set and channel/group conditions currently hold."""
    _ = raise_on_timeout
    if not db.is_premium_label_enabled(user_id):
        return False
    return await premium_label_conditions_ok(bot, db, user_id)


def premium_label_suffix(dest_type: str, *, lang: str = "en") -> str:
    """Footer line for publications while the label opt-in is on."""
    from config import TELEGRAM_BOT_USERNAME
    from i18n import t

    dest = (dest_type or "").strip().lower()
    if dest in ("discord", "webhook", "max", "vk"):
        return t("premium_label_mark_web", lang, url=PREMIUM_LABEL_SITE_URL)
    bot = (TELEGRAM_BOT_USERNAME or "twitchbot_game").lstrip("@")
    return t("premium_label_mark_tg", lang, bot=bot)


def append_premium_label_mark(
    text: str,
    db: "Database",
    owner_id: int,
    dest_type: str,
    *,
    lang: str | None = None,
) -> str:
    """Append attribution footer when the owner has the label checkbox on."""
    if not db.is_premium_label_enabled(owner_id):
        return text
    from i18n import DEFAULT_LOCALE

    locale = lang or db.get_user_locale(owner_id) or DEFAULT_LOCALE
    mark = premium_label_suffix(dest_type, lang=locale)
    if not mark:
        return text
    body = text or ""
    if mark in body:
        return body
    if not body.strip():
        return mark
    return f"{body.rstrip()}\n\n{mark}"


def clear_premium_label_cond_cache(user_id: int | None = None) -> None:
    if user_id is None:
        _PREMIUM_LABEL_COND_CACHE.clear()
        _CHAT_MEMBER_COUNT_CACHE.clear()
        return
    _PREMIUM_LABEL_COND_CACHE.pop(int(user_id), None)


def clear_chat_member_count_cache(chat_id: int | None = None) -> None:
    if chat_id is None:
        _CHAT_MEMBER_COUNT_CACHE.clear()
        return
    _CHAT_MEMBER_COUNT_CACHE.pop(int(chat_id), None)


def has_feature_sync(
    db: Database,
    user_id: int,
    feature_id: str,
    *,
    channel: str | None = None,
) -> bool:
    """DB-only feature check (no free-chat / demo). Call ensure_trial_expired first.

    Promo channel (marfapr) unlocks every feature for that channel's alerts/chat.
    """
    if paid_features_free():
        return True
    if is_promo_channel(channel, db):
        return True
    st = get_status(db, user_id)
    if st.has_full_plan:
        return True
    if feature_id in ADVANCED_MODE_FEATURE_IDS:
        if st.feature_active("advanced_mode"):
            return True
        if any(st.feature_active(fid) for fid in _LEGACY_ADVANCED_FEATURE_IDS):
            return True
    elif st.feature_active(feature_id):
        return True
    import beta as beta_features

    return beta_features.grants_premium_feature(db, user_id, feature_id)


def subscription_for_delivery(db: "Database", sub: Any) -> Any:
    """Return sub with advanced options cleared when unentitled (DB row unchanged).

    Used at alert schedule/send time so unpaid advanced_mode settings stay stored
    but do not affect delivery. Promo channel / full plan / paid_features_free
    keep options via has_feature_sync.
    """
    from dataclasses import replace

    from alert_repeats import beta_or_advanced_mode
    from twitch import is_ai_game_cover_image, is_stream_capture_preview_image

    try:
        owner_id = int(getattr(sub, "owner_id"))
    except (TypeError, ValueError, AttributeError):
        return sub
    ensure_trial_expired(db, owner_id)
    channel = getattr(sub, "twitch_username", None)

    def _ok(feature_id: str) -> bool:
        return has_feature_sync(db, owner_id, feature_id, channel=channel)

    kw: dict[str, Any] = {}
    if not _ok("ignore_keywords"):
        kw["ignore_keywords"] = ""
        kw["use_global_ignore"] = False
    if not _ok("category_filter"):
        kw["category_filter"] = ""
    if not _ok("delay"):
        kw["delay_minutes"] = 0
    if not _ok("delete_prev"):
        kw["delete_previous"] = False
        kw["delete_other_alerts"] = False
    if not _ok("pin_message"):
        kw["pin_message"] = False
    if not _ok("custom_buttons"):
        kw["custom_buttons"] = "[]"
        kw["button_style"] = ""
    if not _ok("multistream"):
        kw["multistream_channels"] = ""
    if not _ok("advanced_mode"):
        kw["notify_on_collab"] = False
        kw["collab_message_template"] = ""
        kw["collab_edit_previous"] = False
        kw["end_edit_live_alert"] = False
        from rich_template import maybe_plain_unentitled_template

        tmpl = str(getattr(sub, "message_template", "") or "")
        plain_tmpl = maybe_plain_unentitled_template(tmpl)
        if plain_tmpl != tmpl:
            kw["message_template"] = plain_tmpl
    if not _ok("schedule_cancel"):
        kw["notify_on_schedule_cancel"] = False
        kw["schedule_cancel_template"] = ""
    if not beta_or_advanced_mode(db, owner_id, has_advanced_mode=_ok("advanced_mode")):
        kw["repeat_notify_minutes"] = ""
        kw["block_overlap"] = False
        kw["block_repeat_when_last"] = False
    image_id = getattr(sub, "image_file_id", None)
    if is_ai_game_cover_image(image_id) and not _ok("ai_image"):
        kw["image_file_id"] = None
    elif is_stream_capture_preview_image(image_id) and not _ok("stream_video_preview"):
        kw["image_file_id"] = None
    if not kw:
        return sub
    try:
        return replace(sub, **kw)
    except TypeError:
        # Non-dataclass stubs in self_check / duck-typed rows.
        for key, val in kw.items():
            setattr(sub, key, val)
        return sub


def is_advanced_mode_enabled(
    db: Database, user_id: int, *, entitled: bool | None = None
) -> bool:
    """Extras checklist (ignore/delay/repeat/delete/chat) is always shown.

    Individual Premium toggles are gated on the Extras screen / wizard steps.
    ``entitled`` is ignored (kept for call-site compatibility).
    """
    _ = (db, user_id, entitled)
    return True


async def advanced_mode_on(
    bot: Bot, db: Database, user_id: int, *, channel: str | None = None
) -> bool:
    """Always on — Extras screen for everyone; Premium gates individual options."""
    _ = (bot, db, user_id, channel)
    return True


def migrate_advanced_mode_defaults(
    db: Database, *, dry_run: bool = False
) -> tuple[int, int, int]:
    """Materialize users.advanced_mode from product defaults.

    ON only when DB-entitled for advanced_mode (full plan / feature / legacy
    à la carte) and at least one alert already uses ignore / delay / repeat /
    delete. Everyone else → OFF. Overwrites previous setting.

    Returns (examined, set_on, set_off).
    """
    examined = set_on = set_off = 0
    for user_id in sorted(set(db.get_notify_user_ids())):
        examined += 1
        ensure_trial_expired(db, user_id)
        desired = has_feature_sync(
            db, user_id, "advanced_mode"
        ) and db.owner_has_advanced_subscription_options(user_id)
        current = db.get_advanced_mode_setting(user_id)
        if current is not None and current is desired:
            continue
        if dry_run:
            if desired:
                set_on += 1
            else:
                set_off += 1
            continue
        db.set_advanced_mode_setting(user_id, desired)
        if desired:
            set_on += 1
        else:
            set_off += 1
    return examined, set_on, set_off


async def has_feature(
    bot: Bot,
    db: Database,
    user_id: int,
    feature_id: str,
    *,
    channel: str | None = None,
) -> bool:
    from demo_mode import is_active

    if paid_features_free():
        return True
    ensure_trial_expired(db, user_id)
    if is_active(user_id):
        # Force-free UX, but promo channels still unlock like a real free user.
        return is_promo_channel(channel, db)
    if has_feature_sync(db, user_id, feature_id, channel=channel):
        return True
    if await is_free_chat_member(bot, user_id):
        return True
    return await is_premium_label_entitled(bot, db, user_id)


async def has_premium(bot: Bot, db: Database, user_id: int) -> bool:
    """Full Premium (all features). Demo always False."""
    from demo_mode import is_active

    if paid_features_free():
        return True
    ensure_trial_expired(db, user_id)
    if is_active(user_id):
        return False
    if get_status(db, user_id).has_full_plan:
        return True
    if await is_free_chat_member(bot, user_id):
        return True
    return await is_premium_label_entitled(bot, db, user_id)


def free_active_limit() -> int:
    return PREMIUM_FREE_ACTIVE_LIMIT


# Per-user Stars price override (gift / test). Applies to month/year/life/feature.
_STARS_BY_USER: dict[int, int] = {
    249097744: 1,
}


def _stars_override(user_id: int | None) -> int | None:
    if user_id is None:
        return None
    return _STARS_BY_USER.get(int(user_id))


def has_custom_stars_price(user_id: int) -> bool:
    return _stars_override(user_id) is not None


def stars_price(user_id: int | None = None) -> int:
    o = _stars_override(user_id)
    return o if o is not None else PREMIUM_STARS_AMOUNT


def clear_premium(db: Database, user_id: int) -> None:
    """Drop full Premium + feature unlocks for a user (DB only; free-chat still applies)."""
    db.clear_premium(user_id)


def stars_year_price(user_id: int | None = None) -> int:
    o = _stars_override(user_id)
    return o if o is not None else PREMIUM_STARS_YEAR


def stars_lifetime_price(user_id: int | None = None) -> int:
    o = _stars_override(user_id)
    return o if o is not None else PREMIUM_STARS_LIFETIME


def stars_feature_price(user_id: int | None = None) -> int:
    o = _stars_override(user_id)
    return o if o is not None else PREMIUM_STARS_FEATURE


def stars_channel_price(user_id: int | None = None) -> int:
    o = _stars_override(user_id)
    return o if o is not None else PREMIUM_CHANNEL_STARS


def stars_period() -> int:
    return PREMIUM_SUBSCRIPTION_PERIOD


def year_seconds() -> int:
    return PREMIUM_YEAR_SECONDS


def trial_days() -> int:
    return PREMIUM_TRIAL_DAYS


def twitch_channel_login() -> str:
    return PREMIUM_TWITCH_LOGIN


# is_demo rows (+ welcome seed write path): mute repeats after a send.
DEMO_SUPPRESS_REPEAT_MINUTES = 180
# Back-compat alias for imports/tests.
DEMO_PROMO_SUPPRESS_REPEAT_MINUTES = DEMO_SUPPRESS_REPEAT_MINUTES


def effective_suppress_repeat_minutes(sub: Any) -> int:
    """Minutes used at send/cooldown time (is_demo always 180)."""
    if bool(getattr(sub, "is_demo", False)):
        return DEMO_SUPPRESS_REPEAT_MINUTES
    return max(0, int(getattr(sub, "suppress_repeat_minutes", 0) or 0))


def suppress_repeat_minutes_for_create(
    *,
    twitch_username: str | None = None,
    is_demo: bool = False,
    requested: int = 0,
) -> int:
    """Persist 180 for is_demo creates; otherwise the wizard value.

    Manual marfapr (is_demo=False) keeps ``requested`` — no forced mute.
    ``twitch_username`` kept for call-site compat; login must not force mute.
    """
    _ = twitch_username
    if is_demo:
        return DEMO_SUPPRESS_REPEAT_MINUTES
    return max(0, int(requested or 0))


@dataclass(frozen=True)
class ActiveSubscriptionSlots:
    unlimited: bool
    remaining: int


def _enabled_count_toward_limit(
    db: Database, user_id: int, *, demo: bool
) -> int:
    """Enabled alerts that consume the free active cap (promo channel excluded)."""
    return sum(
        1
        for s in db.get_subscriptions_by_owner(user_id)
        if s.enabled
        and bool(s.is_demo) is bool(demo)
        and not is_promo_channel(s.twitch_username, db)
    )


def active_subscription_slots(
    db: Database, user_id: int, *, demo: bool | None = None
) -> ActiveSubscriptionSlots:
    """Single source of truth for the free active-alert cap (extra_alerts bypass).

    Use `.remaining` for bulk caps (enable-all, restore, sync import).
    Use `may_enable_subscription()` for a yes/no before enabling one row.
    Promo channel (marfapr) never counts toward the free active cap.
    """
    from demo_mode import is_active

    ensure_trial_expired(db, user_id)
    if demo is None:
        demo = is_active(user_id)
    if not demo and has_feature_sync(db, user_id, "extra_alerts"):
        return ActiveSubscriptionSlots(unlimited=True, remaining=0)
    remaining = max(
        0,
        PREMIUM_FREE_ACTIVE_LIMIT
        - _enabled_count_toward_limit(db, user_id, demo=demo),
    )
    return ActiveSubscriptionSlots(unlimited=False, remaining=remaining)


def may_enable_subscription(
    db: Database,
    user_id: int,
    *,
    demo: bool | None = None,
    twitch_username: str | None = None,
) -> bool:
    if is_promo_channel(twitch_username, db):
        return True
    slots = active_subscription_slots(db, user_id, demo=demo)
    return slots.unlimited or slots.remaining > 0


async def may_enable_subscription_async(
    bot: Bot,
    db: Database,
    user_id: int,
    *,
    demo: bool | None = None,
    twitch_username: str | None = None,
) -> bool:
    from demo_mode import is_active

    if is_promo_channel(twitch_username, db):
        return True
    if demo is None:
        demo = is_active(user_id)
    if not demo and await has_feature(bot, db, user_id, "extra_alerts"):
        return True
    return may_enable_subscription(db, user_id, demo=demo)


def can_enable_more(
    db: Database, user_id: int, *, twitch_username: str | None = None
) -> bool:
    return may_enable_subscription(db, user_id, twitch_username=twitch_username)


async def can_enable_more_async(
    bot: Bot,
    db: Database,
    user_id: int,
    *,
    twitch_username: str | None = None,
) -> bool:
    return await may_enable_subscription_async(
        bot, db, user_id, twitch_username=twitch_username
    )


def ensure_trial_expired(db: Database, user_id: int) -> bool:
    """If trial ended, pause subs and clear trial_until. Returns True if just expired."""
    st = get_status(db, user_id)
    raw = getattr(st, "trial_until", 0)
    # Reject mocks / odd types (int(MagicMock()) is 1 and would false-expire).
    if type(raw) not in (int, float, str, type(None)):
        return False
    try:
        until = int(raw or 0)
    except (TypeError, ValueError):
        return False
    if until <= 0:
        return False
    if until > int(time.time()):
        return False
    # Expired: pause and clear until (keep trial_used).
    db.expire_premium_trial(user_id)
    return True


def trial_expiry_should_notify(
    trial_until: int,
    *,
    now: int | None = None,
    max_age_sec: int | None = None,
) -> bool:
    """True if expiry is fresh enough to DM the user (skip catch-up backlog)."""
    from config import CHECK_INTERVAL

    now_ts = int(time.time() if now is None else now)
    max_age = max_age_sec if max_age_sec is not None else max(int(CHECK_INTERVAL) * 2, 120)
    age = now_ts - int(trial_until)
    return 0 <= age <= max_age


def expire_due_trials(db: Database) -> list[tuple[int, int]]:
    """Pause subs for every user whose trial ended but is not yet cleared.

    Returns [(user_id, trial_until), ...] for rows that were just expired.
    """
    expired: list[tuple[int, int]] = []
    for user_id, trial_until in db.list_expired_trial_users():
        if ensure_trial_expired(db, user_id):
            expired.append((user_id, trial_until))
    return expired


def start_trial(db: Database, user_id: int) -> tuple[bool, str]:
    """Returns (ok, reason_code). reason: started | used | active | has_premium."""
    ensure_trial_expired(db, user_id)
    st = get_status(db, user_id)
    if st.trial_active:
        return False, "active"
    if st.trial_used:
        return False, "used"
    if st.permanent or st.stars_active or st.twitch_active:
        return False, "has_premium"
    until = int(time.time()) + trial_days() * 86400
    db.set_premium_trial(user_id, until_unix=until, used=True)
    return True, "started"


async def resolve_marfapr_user(twitch: TwitchClient) -> dict[str, Any] | None:
    return await asyncio.to_thread(twitch.get_user, PREMIUM_TWITCH_LOGIN)


def apply_stars_payment(
    db: Database,
    user_id: int,
    *,
    charge_id: str,
    until_unix: int,
    stars_paid: int | None = None,
    credit_referral: bool = True,
) -> None:
    db.upsert_user(user_id)
    db.set_premium_stars(
        user_id,
        charge_id=charge_id,
        until_unix=until_unix,
        canceled=False,
    )
    db.set_premium_stars_grace_until(user_id, 0)
    db.set_premium_stars_pay_reminded_until(user_id, 0)
    clear = getattr(db, "clear_premium_pay_started", None)
    if callable(clear):
        clear(user_id)
    if credit_referral:
        credit_referral_commission(
            db,
            invitee_id=user_id,
            charge_id=charge_id,
            stars_paid=stars_paid if stars_paid is not None else stars_price(user_id),
        )


def apply_lifetime_payment(
    db: Database,
    user_id: int,
    *,
    charge_id: str,
    stars_paid: int | None = None,
    credit_referral: bool = True,
) -> None:
    db.upsert_user(user_id)
    db.set_premium_permanent(user_id, True)
    db.set_premium_stars_grace_until(user_id, 0)
    db.set_premium_stars_pay_reminded_until(user_id, 0)
    clear = getattr(db, "clear_premium_pay_started", None)
    if callable(clear):
        clear(user_id)
    if credit_referral:
        credit_referral_commission(
            db,
            invitee_id=user_id,
            charge_id=charge_id,
            stars_paid=(
                stars_paid
                if stars_paid is not None
                else stars_lifetime_price(user_id)
            ),
        )


def apply_features_payment(
    db: Database,
    user_id: int,
    *,
    feature_ids: list[str] | tuple[str, ...],
    charge_id: str,
    until_unix: int,
    stars_paid: int | None = None,
) -> None:
    allowed = set(purchasable_feature_ids())
    ids = [fid for fid in feature_ids if fid in allowed]
    if not ids:
        return
    db.upsert_user(user_id)
    db.extend_premium_features(
        user_id,
        ids,
        until_unix=until_unix,
        charge_id=charge_id,
    )
    clear_feat_pay_reminded_for(db, user_id, ids)
    clear = getattr(db, "clear_premium_pay_started", None)
    if callable(clear):
        clear(user_id)
    if "advanced_mode" in ids:
        db.set_advanced_mode_setting(user_id, True)
    credit_referral_commission(
        db,
        invitee_id=user_id,
        charge_id=charge_id,
        stars_paid=stars_paid
        if stars_paid is not None
        else stars_feature_price(user_id) * max(1, len(ids)),
    )


def apply_premium_channel_payment(
    db: Database,
    user_id: int,
    *,
    twitch_user_id: str,
    twitch_login: str,
    display_name: str,
    charge_id: str,
    until_unix: int,
    stars_paid: int | None = None,
) -> None:
    """Stars subscription: channel gets promo status until until_unix."""
    db.upsert_premium_channel(
        twitch_user_id=str(twitch_user_id),
        twitch_login=str(twitch_login).strip().lower(),
        display_name=str(display_name or twitch_login),
        owner_telegram_id=int(user_id),
        charge_id=charge_id,
        until_unix=int(until_unix or 0),
        canceled=False,
    )
    credit_referral_commission(
        db,
        invitee_id=user_id,
        charge_id=charge_id,
        stars_paid=stars_paid if stars_paid is not None else stars_channel_price(user_id),
    )


def gift_duration_seconds(kind: str) -> int:
    if kind == "month":
        return stars_period()
    if kind == "year":
        return year_seconds()
    return 0


def apply_gift_purchase_commission(
    db: Database,
    *,
    buyer_id: int,
    charge_id: str,
    kind: str,
    stars_paid: int,
) -> None:
    """Referral commission for the gift buyer (payer), not the recipient."""
    if kind == "life":
        default = stars_lifetime_price(buyer_id)
    elif kind == "year":
        default = stars_year_price(buyer_id)
    else:
        default = stars_price(buyer_id)
    credit_referral_commission(
        db,
        invitee_id=buyer_id,
        charge_id=charge_id,
        stars_paid=stars_paid if stars_paid > 0 else default,
    )


def apply_gift_redeem(
    db: Database,
    token: str,
    recipient_id: int,
) -> tuple[object, int] | None:
    """Claim a ready gift for recipient. Returns (gift, until_unix) or None.

    until_unix is 0 for lifetime. No referral commission (already credited on purchase).
    """
    gift = db.get_premium_gift(token)
    if gift is None or gift.status != "ready":
        return None
    rid = int(recipient_id)
    if rid <= 0:
        return None
    now = int(time.time())
    st = get_status(db, rid)
    if gift.kind == "life":
        claimed = db.redeem_premium_gift(token, rid, until_unix=0)
        if claimed is None:
            return None
        apply_lifetime_payment(
            db,
            rid,
            charge_id=claimed.charge_id,
            stars_paid=claimed.stars,
            credit_referral=False,
        )
        return claimed, 0
    period = gift_duration_seconds(gift.kind)
    if period <= 0:
        return None
    base = now
    if st.stars_active and st.stars_until > base:
        base = int(st.stars_until)
    until = base + period
    claimed = db.redeem_premium_gift(token, rid, until_unix=until)
    if claimed is None:
        return None
    apply_stars_payment(
        db,
        rid,
        charge_id=claimed.charge_id,
        until_unix=until,
        stars_paid=claimed.stars,
        credit_referral=False,
    )
    db.set_premium_stars_canceled(rid, True)
    return claimed, until


def credit_referral_commission(
    db: Database,
    *,
    invitee_id: int,
    charge_id: str,
    stars_paid: int,
) -> bool:
    from config import REFERRAL_COMMISSION_PERCENT

    if not ENABLE_PARTNER:
        return False
    referrer_id = db.get_referred_by(invitee_id)
    if not referrer_id:
        return False
    paid = int(stars_paid)
    if paid <= 0 or not charge_id:
        return False
    commission = paid * int(REFERRAL_COMMISSION_PERCENT) // 100
    if commission <= 0:
        return False
    return db.add_referral_credit(
        referrer_id=referrer_id,
        invitee_id=invitee_id,
        charge_id=charge_id,
        stars_paid=paid,
        commission_stars=commission,
    )


TWITCH_SUB_GRACE_SECONDS = 24 * 3600
STARS_PAY_REMIND_SECONDS = 24 * 3600
STARS_GRACE_SECONDS = 24 * 3600


def _twitch_refresh_requires_reauth(exc: BaseException) -> bool:
    """True when Twitch rejected the refresh token (not a transient outage)."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return False
    try:
        status = int(getattr(resp, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return False
    # Token endpoint: 400/401 = dead/revoked refresh; 5xx/network stay retryable.
    return status in (400, 401)


def clear_twitch_premium_grace(db: Database, user_id: int) -> None:
    if db.get_premium_twitch_grace_until(user_id):
        db.set_premium_twitch_grace_until(user_id, 0)


def clear_stars_premium_grace(db: Database, user_id: int) -> None:
    if db.get_premium_stars_grace_until(user_id):
        db.set_premium_stars_grace_until(user_id, 0)


def enter_twitch_premium_grace(
    db: Database, user_id: int, *, now: int | None = None
) -> bool:
    """Keep Twitch Premium for 24h after Helix says the channel sub is gone.

    Returns True when grace was just started (caller should DM once).
    """
    ts = int(now if now is not None else time.time())
    grace_until = int(db.get_premium_twitch_grace_until(user_id) or 0)
    if grace_until > ts:
        # Still inside an existing window — keep entitlement, no second DM.
        db.set_premium_twitch(user_id, active=True)
        return False
    if grace_until > 0 and grace_until <= ts:
        db.set_premium_twitch(user_id, active=False)
        db.set_premium_twitch_grace_until(user_id, 0)
        return False
    db.set_premium_twitch(user_id, active=True)
    db.set_premium_twitch_grace_until(user_id, ts + TWITCH_SUB_GRACE_SECONDS)
    return True


def enter_stars_premium_grace(
    db: Database, user_id: int, *, now: int | None = None
) -> bool:
    """Keep Stars Premium for 24h after stars_until; True if grace just started."""
    ts = int(now if now is not None else time.time())
    grace_until = int(db.get_premium_stars_grace_until(user_id) or 0)
    if grace_until > ts:
        return False
    if grace_until > 0 and grace_until <= ts:
        db.set_premium_stars(
            user_id, charge_id="", until_unix=0, canceled=True, touch_paid_at=False
        )
        db.set_premium_stars_grace_until(user_id, 0)
        return False
    db.set_premium_stars_grace_until(user_id, ts + STARS_GRACE_SECONDS)
    return True


@dataclass(frozen=True)
class PayReminder:
    """One pay-reminder DM candidate (stars / à-la-carte / channel)."""

    user_id: int
    kind: str  # stars | feat | channel
    until_unix: int
    feature_ids: tuple[str, ...] = ()
    # Canceled / one-shot rows that need a full-price renew invoice.
    invoice_feature_ids: tuple[str, ...] = ()
    channel_twitch_user_id: str = ""
    channel_login: str = ""
    channel_canceled: bool = False
    # month | year | life — for stars reminders (year gets «Продлить» invoice).
    stars_plan_kind: str = ""


def stars_plan_kind(db: Database, user_id: int) -> str:
    """Best-effort plan kind for the current Stars entitlement."""
    st = get_status(db, user_id)
    cid = str(st.stars_charge_id or "").strip()
    if cid:
        purchase = db.get_premium_purchase_by_charge(cid)
        if purchase is not None:
            k = str(purchase.kind or "").strip()
            if k == "year":
                return "year"
            if k == "life":
                return "life"
            if k in ("month", "legacy"):
                return "month"
        gift = db.find_premium_gift_by_charge(cid)
        if gift is not None:
            gk = str(gift.kind or "").strip()
            if gk in ("year", "life", "month"):
                return gk
    return "month"


def stars_year_extend_until(
    db: Database, user_id: int, *, now: int | None = None
) -> int:
    """Until unix after paying another year (stacks on remaining paid time)."""
    ts = int(now if now is not None else time.time())
    st = get_status(db, user_id)
    base = ts
    if st.stars_active and int(st.stars_until) > base:
        base = int(st.stars_until)
    return base + year_seconds()


def claim_stars_pay_reminders(
    db: Database, *, now: int | None = None
) -> list[tuple[int, int]]:
    """Users with Stars ending within 24h; mark reminded. Returns [(user_id, until)]."""
    ts = int(now if now is not None else time.time())
    claimed: list[tuple[int, int]] = []
    for user_id, until in db.list_stars_pay_reminder_candidates(
        now_unix=ts, within_seconds=STARS_PAY_REMIND_SECONDS
    ):
        db.set_premium_stars_pay_reminded_until(user_id, until)
        claimed.append((user_id, until))
    return claimed


def claim_pay_reminders(
    db: Database, *, now: int | None = None
) -> list[PayReminder]:
    """Stars + à-la-carte + channel rows ending within 24h; mark reminded."""
    ts = int(now if now is not None else time.time())
    horizon = ts + STARS_PAY_REMIND_SECONDS
    out: list[PayReminder] = []

    for user_id, until in claim_stars_pay_reminders(db, now=ts):
        out.append(
            PayReminder(
                user_id=user_id,
                kind="stars",
                until_unix=until,
                stars_plan_kind=stars_plan_kind(db, user_id),
            )
        )

    for user_id, raw in db.list_users_with_premium_features():
        features, _charges, canceled = parse_premium_features_blob(raw)
        reminded = db.get_premium_feat_pay_reminded(user_id)
        due: dict[int, list[str]] = {}
        for fid, until in features.items():
            u = int(until or 0)
            if u <= ts or u > horizon:
                continue
            if int(reminded.get(fid) or 0) == u:
                continue
            due.setdefault(u, []).append(fid)
        if not due:
            continue
        new_reminded = dict(reminded)
        for until, fids in sorted(due.items()):
            ids = tuple(sorted(fids))
            invoice_ids = tuple(
                fid for fid in ids if bool(canceled.get(fid))
            )
            out.append(
                PayReminder(
                    user_id=int(user_id),
                    kind="feat",
                    until_unix=int(until),
                    feature_ids=ids,
                    invoice_feature_ids=invoice_ids,
                )
            )
            for fid in ids:
                new_reminded[fid] = int(until)
        db.set_premium_feat_pay_reminded(user_id, new_reminded)

    for row in db.list_channel_pay_reminder_candidates(
        now_unix=ts, within_seconds=STARS_PAY_REMIND_SECONDS
    ):
        owner_id, twitch_user_id, login, until, canceled = row
        db.set_premium_channel_pay_reminded_until(twitch_user_id, until)
        out.append(
            PayReminder(
                user_id=int(owner_id),
                kind="channel",
                until_unix=int(until),
                channel_twitch_user_id=str(twitch_user_id),
                channel_login=str(login),
                channel_canceled=bool(canceled),
            )
        )
    return out


def clear_feat_pay_reminded_for(
    db: Database, user_id: int, feature_ids: list[str] | tuple[str, ...]
) -> None:
    """Drop reminded markers after a fresh feature payment / clear."""
    cur = db.get_premium_feat_pay_reminded(user_id)
    changed = False
    for fid in feature_ids:
        if fid in cur:
            del cur[fid]
            changed = True
    if changed:
        db.set_premium_feat_pay_reminded(user_id, cur)


def process_stars_expiry_grace(
    db: Database, *, now: int | None = None
) -> list[int]:
    """Enter or end Stars grace for expired clocks. Returns user_ids newly in grace."""
    ts = int(now if now is not None else time.time())
    newly: list[int] = []
    for user_id in db.list_expired_stars_user_ids(now_unix=ts):
        if enter_stars_premium_grace(db, user_id, now=ts):
            newly.append(user_id)
    return newly


def refresh_twitch_premium(
    db: Database,
    twitch: TwitchClient,
    user_id: int,
    *,
    broadcaster_id: str | None = None,
) -> tuple[bool, bool, bool]:
    """Re-check Twitch channel sub; update cache.

    Returns (still_active, newly_marked_reauth, newly_entered_grace).
    """
    status = db.get_premium_status(user_id)
    refresh = db.get_premium_twitch_refresh(user_id)
    if not refresh or not status.twitch_user_id:
        if status.twitch_active:
            db.set_premium_twitch(user_id, active=False)
        clear_twitch_premium_grace(db, user_id)
        return False, False, False
    # Dead token already flagged — wait for OAuth reauth; do not hammer Twitch hourly.
    if db.get_premium_twitch_needs_reauth(user_id):
        if status.twitch_active:
            db.set_premium_twitch(user_id, active=False)
        clear_twitch_premium_grace(db, user_id)
        return False, False, False
    try:
        token_data = twitch.refresh_user_token(refresh)
        access = token_data.get("access_token") or ""
        new_refresh = token_data.get("refresh_token") or refresh
        if new_refresh != refresh:
            db.set_premium_twitch_refresh(user_id, new_refresh)
        b_id = broadcaster_id
        if not b_id:
            broadcaster = twitch.get_user(PREMIUM_TWITCH_LOGIN)
            if not broadcaster:
                db.set_premium_twitch(user_id, active=False)
                clear_twitch_premium_grace(db, user_id)
                return False, False, False
            b_id = str(broadcaster["id"])
        active = twitch.check_user_subscription(
            access, broadcaster_id=b_id, user_id=status.twitch_user_id
        )
        db.set_premium_twitch_needs_reauth(user_id, False)
        if active:
            db.set_premium_twitch(
                user_id,
                active=True,
                twitch_user_id=status.twitch_user_id,
                refresh_token=new_refresh,
            )
            clear_twitch_premium_grace(db, user_id)
            return True, False, False
        # No Helix sub: 24h grace if they still had (or just had) Twitch Premium.
        was_entitled = bool(status.twitch_active) or bool(
            db.get_premium_twitch_grace_until(user_id)
        )
        db.set_premium_twitch_refresh(user_id, new_refresh)
        if was_entitled:
            newly_grace = enter_twitch_premium_grace(db, user_id)
            still = bool(db.get_premium_status(user_id).twitch_active)
            return still, False, newly_grace
        db.set_premium_twitch(
            user_id,
            active=False,
            twitch_user_id=status.twitch_user_id,
            refresh_token=new_refresh,
        )
        clear_twitch_premium_grace(db, user_id)
        return False, False, False
    except Exception as exc:
        if not _twitch_refresh_requires_reauth(exc):
            logger.warning(
                "Twitch premium refresh transient failure for %s: %s",
                user_id,
                exc,
            )
            return bool(status.twitch_active), False, False
        logger.exception("Twitch premium refresh failed for %s", user_id)
        already = db.get_premium_twitch_needs_reauth(user_id)
        db.set_premium_twitch(user_id, active=False)
        clear_twitch_premium_grace(db, user_id)
        if not already:
            db.set_premium_twitch_needs_reauth(user_id, True)
            return False, True, False
        return False, False, False


def prune_expired_premium_clocks(db: Database, user_id: int) -> bool:
    """Advance Stars grace / clear after grace; prune expired à-la-carte rows."""
    st = get_status(db, user_id)
    now = int(time.time())
    changed = False
    if st.stars_until > 0 and st.stars_until <= now:
        before = int(db.get_premium_stars_grace_until(user_id) or 0)
        enter_stars_premium_grace(db, user_id, now=now)
        after_st = get_status(db, user_id)
        if before != int(db.get_premium_stars_grace_until(user_id) or 0) or (
            st.stars_until > 0 and after_st.stars_until == 0
        ):
            changed = True
        st = after_st
    elif int(st.stars_grace_until or 0) > 0 and int(st.stars_grace_until) <= now:
        db.set_premium_stars(
            user_id, charge_id="", until_unix=0, canceled=True, touch_paid_at=False
        )
        db.set_premium_stars_grace_until(user_id, 0)
        changed = True
        st = get_status(db, user_id)
    for fid, until in list(st.features.items()):
        if int(until or 0) <= now:
            db.clear_premium_feature(user_id, fid)
            changed = True
    return changed


def pause_unentitled_subscriptions(db: Database, user_id: int) -> int:
    """Disable enabled alerts the user may no longer keep (DB-only, no free-chat).

    - Non-live types without alert_types / full plan / promo → paused
    - Over free active cap without extra_alerts → oldest kept, excess paused
    Returns number of subscriptions just paused.
    """
    from demo_mode import is_active

    ensure_trial_expired(db, user_id)
    if paid_features_free() or is_active(user_id):
        return 0
    prune_expired_premium_clocks(db, user_id)
    paused = 0
    for sub in db.get_subscriptions_by_owner(user_id):
        if not sub.enabled or bool(getattr(sub, "is_demo", False)):
            continue
        if alert_type_entitled_sync(db, user_id, sub):
            continue
        if db.toggle_subscription(sub.id, user_id) is False:
            paused += 1
    if has_feature_sync(db, user_id, "extra_alerts"):
        return paused
    enabled = [
        s
        for s in db.get_subscriptions_by_owner(user_id)
        if s.enabled
        and not bool(getattr(s, "is_demo", False))
        and not is_promo_channel(s.twitch_username, db)
    ]
    enabled.sort(key=lambda s: int(s.id))
    for sub in enabled[PREMIUM_FREE_ACTIVE_LIMIT:]:
        if db.toggle_subscription(sub.id, user_id) is False:
            paused += 1
    return paused


def _unentitled_candidate_user_ids(db: Database) -> list[int]:
    """DB-only: owners with enabled alerts that look overdue for pause.

    Runs off the asyncio loop via to_thread — full notify-user scan was
    blocking APScheduler for tens of seconds (premium phase ≈ CHECK_INTERVAL).
    """
    if paid_features_free():
        return []
    now = int(time.time())
    candidates: list[int] = []
    for user_id in db.get_owners_with_enabled_subscriptions():
        enabled = [
            s
            for s in db.get_subscriptions_by_owner(user_id)
            if s.enabled and not bool(getattr(s, "is_demo", False))
        ]
        if not enabled:
            continue
        st = get_status(db, user_id)
        stars_expired = (
            st.stars_until > 0
            and st.stars_until <= now
            and int(st.stars_grace_until or 0) <= now
        )
        clocks_expired = stars_expired or any(
            int(u or 0) <= now for u in st.features.values()
        )
        type_blocked = any(
            not alert_type_entitled_sync(db, user_id, s) for s in enabled
        )
        over_cap = (
            not has_feature_sync(db, user_id, "extra_alerts")
            and sum(
                1
                for s in enabled
                if not is_promo_channel(s.twitch_username, db)
            )
            > PREMIUM_FREE_ACTIVE_LIMIT
        )
        if clocks_expired or type_blocked or over_cap:
            candidates.append(user_id)
    return candidates


async def revoke_stale_premium_labels(
    bot: Bot, db: Database
) -> list[int]:
    """Clear label opt-in when conditions fail. Returns user ids that lost it.

    Caller sends the one-shot DM. Checkbox off → no more attribution footer.
    """
    if paid_features_free():
        return []
    try:
        user_ids = await asyncio.to_thread(db.list_users_with_premium_label_enabled)
    except Exception:
        logger.exception("list_users_with_premium_label_enabled failed")
        return []
    lost: list[int] = []
    for user_id in user_ids:
        clear_premium_label_cond_cache(user_id)
        if await premium_label_conditions_ok(
            bot, db, user_id, use_cache=False
        ):
            continue
        try:
            db.set_premium_label_enabled(user_id, False)
        except Exception:
            logger.exception("clear premium_label_enabled failed for %s", user_id)
            continue
        clear_premium_label_cond_cache(user_id)
        # Skip pause when another full-plan path still applies.
        if get_status(db, user_id).has_full_plan:
            lost.append(int(user_id))
            continue
        if await is_free_chat_member(bot, user_id):
            lost.append(int(user_id))
            continue
        await asyncio.to_thread(pause_unentitled_subscriptions, db, user_id)
        lost.append(int(user_id))
    return lost


async def expire_unentitled_alerts(bot: Bot, db: Database) -> int:
    """Pause alerts that lost entitlement after Stars / feature expiry.

    Skips free-chat members (they still get full Premium via has_feature).
    Time-budgeted so a Telegram blip cannot stall check_streams past CHECK_INTERVAL;
    leftover candidates are picked up on the next tick. On free-chat check timeout,
    skip that user this tick (do not pause — avoid punishing free-chat on blips).
    Returns total paused subscription rows.
    """
    if paid_features_free():
        return 0
    candidates = await asyncio.to_thread(_unentitled_candidate_user_ids, db)
    deadline = time.monotonic() + _EXPIRE_UNENTITLED_BUDGET_SEC
    total = 0
    for i, user_id in enumerate(candidates):
        if time.monotonic() >= deadline:
            left = len(candidates) - i
            logger.warning(
                "expire_unentitled_alerts budget %.0fs hit; %s left for next tick",
                _EXPIRE_UNENTITLED_BUDGET_SEC,
                left,
            )
            break
        try:
            member = await is_free_chat_member(
                bot, user_id, raise_on_timeout=True
            )
        except asyncio.TimeoutError:
            logger.warning(
                "free-chat check timed out for %s; skip this tick", user_id
            )
            continue
        if member:
            continue
        if await is_premium_label_entitled(bot, db, user_id):
            continue
        n = await asyncio.to_thread(pause_unentitled_subscriptions, db, user_id)
        if n:
            total += n
            logger.info(
                "Paused %s unentitled alert(s) for user %s", n, user_id
            )
    return total


def is_live_only_alert(sub: Any) -> bool:
    """True if alert is live-start only (free-tier type)."""
    from db.models import (
        is_giveaway_watch_sub,
        is_release_watch_sub,
    )

    if is_release_watch_sub(sub) or is_giveaway_watch_sub(sub):
        return True
    return bool(
        getattr(sub, "notify_on_live", True)
        and not getattr(sub, "notify_on_end", False)
        and not getattr(sub, "notify_on_category_change", False)
        and not getattr(sub, "schedule_reminder_configured", False)
        and not getattr(sub, "notify_on_drops", False)
    )


def alert_type_entitled_sync(
    db: Database,
    user_id: int,
    sub: Any,
) -> bool:
    """DB-only: free tier may only enable live-start alerts (promo channel exempt)."""
    ensure_trial_expired(db, user_id)
    if is_live_only_alert(sub):
        return True
    channel = getattr(sub, "twitch_username", None)
    return has_feature_sync(db, user_id, "alert_types", channel=channel)


async def alert_type_entitled(
    bot: Bot,
    db: Database,
    user_id: int,
    sub: Any,
) -> bool:
    """Like alert_type_entitled_sync, plus free-chat Premium via has_feature."""
    ensure_trial_expired(db, user_id)
    if is_live_only_alert(sub):
        return True
    channel = getattr(sub, "twitch_username", None)
    return await has_feature(bot, db, user_id, "alert_types", channel=channel)


SURCHARGE_PLAN_KEY = "_plan"
SURCHARGE_CHANNEL_KEY = "_channel"
# User-initiated Stars refund window (Telegram Bot API practical limit).
USER_REFUND_WINDOW_SEC = 3 * 86400


def _parse_purchase_paid_unix(paid_at: str) -> int:
    raw = str(paid_at or "").strip()
    if not raw:
        return 0
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            dt = datetime.strptime(raw.replace("Z", "+0000"), fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    try:
        # Postgres often returns "2026-09-15 15:54:35.084766+00"
        cleaned = raw
        if cleaned.endswith("+00"):
            cleaned = cleaned[:-3] + "+0000"
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def feature_billing_anchor_until(
    st: PremiumStatus, *, now: int | None = None
) -> int:
    """Soonest à-la-carte until used as the shared billing date.

    Prefer auto-renewing (not canceled) features — that is the Telegram
    charge date. Fall back to any still-active one-shot / prorated row.
    """
    ts = int(now if now is not None else time.time())
    renewing = [
        int(u)
        for fid, u in st.features.items()
        if int(u) > ts and not st.is_feature_canceled(fid)
    ]
    if renewing:
        return min(renewing)
    active = [int(u) for u in st.features.values() if int(u) > ts]
    return min(active) if active else 0


def prorate_remaining_stars(
    *,
    stars: int,
    now: int,
    until_unix: int,
    period: int | None = None,
) -> int:
    """Stars for time left until until_unix (ceil, min 1 if any time left)."""
    amount = max(0, int(stars or 0))
    period_s = max(1, int(period if period is not None else stars_period()))
    remaining = int(until_unix) - int(now)
    if amount <= 0 or remaining <= 0:
        return 0
    if remaining >= period_s:
        return amount
    return max(1, (amount * remaining + period_s - 1) // period_s)


def feature_checkout_stars(
    user_id: int | None,
    feature_count: int,
    *,
    anchor_until: int = 0,
    now: int | None = None,
) -> tuple[int, int | None, int]:
    """À-la-carte checkout: (charge_stars, subscription_period|None, prorate_until).

    Mid-cycle adds (remaining < one period) are one-shot prorated to the
    existing feature billing date — Telegram would lock a discounted
    subscription_period forever (same constraint as promo codes).
    """
    n = max(1, int(feature_count))
    unit = stars_feature_price(user_id)
    monthly = unit * n
    ts = int(now if now is not None else time.time())
    anchor = int(anchor_until or 0)
    period = stars_period()
    if 0 < (anchor - ts) < period:
        per = prorate_remaining_stars(
            stars=unit, now=ts, until_unix=anchor, period=period
        )
        return per * n, None, anchor
    return monthly, period, 0


def prorate_refund_surcharge_stars(
    *,
    stars: int,
    paid_unix: int,
    refund_unix: int,
    until_unix: int = 0,
) -> int:
    """Stars owed for days used before a refund (ceil, min 1 if any use)."""
    amount = max(0, int(stars or 0))
    if amount <= 0 or paid_unix <= 0 or refund_unix <= paid_unix:
        return 0
    period = (
        max(1, int(until_unix) - int(paid_unix))
        if int(until_unix or 0) > int(paid_unix)
        else max(1, int(stars_period()))
    )
    used = min(period, int(refund_unix) - int(paid_unix))
    if used <= 0:
        return 0
    return max(1, (amount * used + period - 1) // period)


def surcharge_bucket_keys(kind: str, features: str = "") -> list[str]:
    k = str(kind or "").strip()
    if k == "feat":
        ids = [p.strip() for p in str(features or "").split(",") if p.strip()]
        return ids or ["feat"]
    if k == "channel":
        return [SURCHARGE_CHANNEL_KEY]
    if k in ("month", "year", "life", "legacy") or k.startswith("gift"):
        return [SURCHARGE_PLAN_KEY]
    return [SURCHARGE_PLAN_KEY]


def refund_surcharge_total(db: Database, user_id: int) -> int:
    return sum(max(0, int(v)) for v in db.get_premium_refund_surcharge(user_id).values())


def refund_surcharge_for_features(
    db: Database, user_id: int, feature_ids: list[str]
) -> int:
    debt = db.get_premium_refund_surcharge(user_id)
    return sum(max(0, int(debt.get(fid, 0))) for fid in feature_ids)


def refund_surcharge_for_plan(db: Database, user_id: int) -> int:
    """Full-plan buy: collect all outstanding refund debt."""
    return refund_surcharge_total(db, user_id)


def refund_surcharge_for_channel(db: Database, user_id: int) -> int:
    return max(0, int(db.get_premium_refund_surcharge(user_id).get(SURCHARGE_CHANNEL_KEY, 0)))


def add_refund_surcharge(
    db: Database, user_id: int, additions: dict[str, int]
) -> dict[str, int]:
    cur = db.get_premium_refund_surcharge(user_id)
    for key, stars in (additions or {}).items():
        k = str(key or "").strip()
        n = max(0, int(stars or 0))
        if not k or n <= 0:
            continue
        cur[k] = max(0, int(cur.get(k, 0))) + n
    db.set_premium_refund_surcharge(user_id, cur)
    return cur


def clear_refund_surcharge_keys(db: Database, user_id: int, keys: list[str]) -> None:
    cur = db.get_premium_refund_surcharge(user_id)
    changed = False
    for key in keys:
        k = str(key or "").strip()
        if k in cur:
            del cur[k]
            changed = True
    if changed:
        db.set_premium_refund_surcharge(user_id, cur)


def clear_all_refund_surcharge(db: Database, user_id: int) -> None:
    db.set_premium_refund_surcharge(user_id, {})


def list_user_refundable_purchases(
    db: Database, user_id: int, *, now: int | None = None
) -> list:
    """Stars purchases paid within USER_REFUND_WINDOW_SEC, not yet user-refunded."""
    ts = int(now if now is not None else time.time())
    after = max(0, ts - USER_REFUND_WINDOW_SEC)
    rows = db.list_premium_purchases_for_user(
        int(user_id),
        paid_after_unix=after,
        exclude_user_refund=True,
    )
    out = []
    for row in rows:
        cid = str(getattr(row, "charge_id", "") or "").strip()
        if not cid or is_lucky_charge(cid):
            continue
        paid_unix = _parse_purchase_paid_unix(str(getattr(row, "paid_at", "") or ""))
        if paid_unix > 0 and paid_unix < after:
            continue
        out.append(row)
    return out


def user_has_refundable_premium(db: Database, user_id: int) -> bool:
    """True when the user has paid Premium active and a refundable purchase."""
    st = get_status(db, user_id)
    paid_active = (
        st.permanent
        or st.stars_paid_active
        or st.has_active_features
        or bool(db.list_premium_channels_for_owner(user_id))
    )
    if not paid_active:
        return False
    return bool(list_user_refundable_purchases(db, user_id))


def purchase_within_user_refund_window(
    purchase, *, now: int | None = None
) -> bool:
    """True when ledger row is within USER_REFUND_WINDOW_SEC and not user-refunded."""
    if purchase is None or bool(getattr(purchase, "user_refund", False)):
        return False
    cid = str(getattr(purchase, "charge_id", "") or "").strip()
    if not cid or is_lucky_charge(cid):
        return False
    paid_unix = _parse_purchase_paid_unix(str(getattr(purchase, "paid_at", "") or ""))
    if paid_unix <= 0:
        return False
    ts = int(now if now is not None else time.time())
    return paid_unix >= ts - USER_REFUND_WINDOW_SEC


def purchase_refund_label_key(kind: str) -> str:
    k = str(kind or "").strip()
    if k == "month":
        return "premium_refund_name_month"
    if k == "year":
        return "premium_refund_name_year"
    if k == "life":
        return "premium_refund_name_life"
    if k == "channel":
        return "premium_refund_name_channel"
    if k == "gift_month":
        return "premium_refund_name_gift_month"
    if k == "gift_year":
        return "premium_refund_name_gift_year"
    if k == "gift_life":
        return "premium_refund_name_gift_life"
    if k == "feat":
        return "premium_refund_name_feat"
    return "premium_refund_name_plan"


def record_refund_surcharge_for_charge(
    db: Database,
    user_id: int,
    charge_id: str,
    *,
    refund_unix: int | None = None,
    stars_fallback: int = 0,
) -> int:
    """Accrue prorated Stars debt after a Telegram refund. Returns stars added."""
    purchase = db.get_premium_purchase_by_charge(charge_id)
    now = int(refund_unix or time.time())
    if purchase is None:
        # No ledger row — cannot prorate fairly; skip.
        return 0
    if bool(getattr(purchase, "user_refund", False)):
        # User-initiated refund — do not add leftover-days surcharge.
        return 0
    paid_unix = _parse_purchase_paid_unix(purchase.paid_at)
    if paid_unix <= 0:
        return 0
    stars = max(0, int(purchase.stars or 0) or int(stars_fallback or 0))
    total = prorate_refund_surcharge_stars(
        stars=stars,
        paid_unix=paid_unix,
        refund_unix=now,
        until_unix=int(purchase.until_unix or 0),
    )
    if total <= 0:
        return 0
    keys = surcharge_bucket_keys(purchase.kind, purchase.features)
    if not keys:
        return 0
    base, rem = divmod(total, len(keys))
    additions = {
        key: base + (1 if i < rem else 0) for i, key in enumerate(keys)
    }
    additions = {k: v for k, v in additions.items() if v > 0}
    if not additions:
        return 0
    add_refund_surcharge(db, user_id, additions)
    return total


def revoke_premium_for_charge(
    db: Database, user_id: int, charge_id: str
) -> list[str]:
    """Immediately drop DB entitlements tied to this Stars charge_id."""
    cid = str(charge_id or "").strip()
    revoked: list[str] = []
    if not cid or user_id <= 0:
        return revoked

    gift = db.find_premium_gift_by_charge(cid)
    if gift is not None:
        recipient = int(gift.recipient_id or 0) if gift.status == "redeemed" else 0
        kind = str(gift.kind or "")
        db.revoke_premium_gift_by_charge(cid)
        revoked.append(f"gift:{kind or 'unknown'}")
        if recipient > 0:
            st = get_status(db, recipient)
            if kind == "life" and st.permanent:
                db.set_premium_permanent(recipient, False)
                revoked.append("gift_life")
            elif st.stars_charge_id == cid:
                db.set_premium_stars(
                    recipient, charge_id="", until_unix=0, canceled=True
                )
                revoked.append("gift_stars")
            pause_unentitled_subscriptions(db, recipient)
        db.delete_referral_credit_by_charge(cid)
        return revoked

    st = get_status(db, user_id)
    if st.stars_charge_id == cid:
        db.set_premium_stars(user_id, charge_id="", until_unix=0, canceled=True)
        revoked.append("stars")
    for fid, fcid in list(st.feature_charges.items()):
        if fcid != cid:
            continue
        db.clear_premium_feature(user_id, fid)
        if fid == "advanced_mode":
            db.set_advanced_mode_setting(user_id, False)
        revoked.append(fid)
    channel = db.get_premium_channel_by_charge(cid)
    if channel and int(channel.owner_telegram_id) == int(user_id):
        if db.delete_premium_channel_by_charge(cid):
            revoked.append(f"channel:{channel.twitch_login}")
    if not revoked:
        credit = db.get_referral_credit_by_charge(cid)
        if (
            credit
            and int(credit.invitee_id) == int(user_id)
            and st.permanent
        ):
            db.set_premium_permanent(user_id, False)
            revoked.append("lifetime")
    db.delete_referral_credit_by_charge(cid)
    pause_unentitled_subscriptions(db, user_id)
    return revoked
