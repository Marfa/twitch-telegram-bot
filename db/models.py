from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

@dataclass
class BotStats:
    users: int
    notify_users: int
    subscriptions_total: int
    subscriptions_enabled: int
    subscriptions_disabled: int
    unique_owners: int
    unique_twitch_channels: int
    premium_paid: int
    sys_updates: int
    sys_availability: int
    sys_other: int
    sys_promo: int
    blocked_users: int
    locale_en: int
    locale_ru: int
    locale_uk: int
    locale_it: int
    locale_es: int
    locale_unset: int
    # Max messenger (local tables; channel subscribers enriched at snapshot/UI).
    max_users: int = 0
    max_destinations_enabled: int = 0
    max_channel_subscribers: int | None = None


@dataclass
class ReferralStats:
    invited: int
    payments: int
    available_stars: int


@dataclass
class ReferralWithdrawal:
    id: int
    user_id: int
    amount: int
    status: str
    created_at: str
    resolved_at: str | None


@dataclass
class AlertHistoryEntry:
    id: int
    owner_id: int
    subscription_id: int | None
    twitch_username: str
    alert_type: str
    message_text: str
    sent_at: str
    twitch_user_id: str = ""
    stream_id: str = ""
    vod_id: str = ""
    vod_offset_seconds: int | None = None
    viewed: bool = False


@dataclass
class AlertDeliveryLogEntry:
    """Ops-only group/channel delivery row (not shown in user alert history)."""

    id: int
    owner_id: int
    subscription_id: int | None
    dest_type: str
    chat_id: int
    message_id: int | None
    thread_id: int | None
    twitch_username: str
    alert_type: str
    sent_at: str
    twitch_user_id: str = ""
    stream_id: str = ""


@dataclass
class WatchPrefs:
    categories: list[dict[str, str]] = field(default_factory=list)
    min_viewers: int = 0
    max_viewers: int | None = None
    language: str | None = None
    tags: list[str] = field(default_factory=list)
    exclude_mature: bool = True
    # realtime = check_streams; digest = hourly job with pagination.
    delivery: str = "realtime"


CATEGORY_WATCH_DELIVERY_REALTIME = "realtime"
CATEGORY_WATCH_DELIVERY_DIGEST = "digest"


def normalize_category_watch_delivery(raw: object) -> str:
    value = str(raw or "").strip().lower()
    if value == CATEGORY_WATCH_DELIVERY_DIGEST:
        return CATEGORY_WATCH_DELIVERY_DIGEST
    return CATEGORY_WATCH_DELIVERY_REALTIME


def category_watch_is_digest(prefs: WatchPrefs | None) -> bool:
    if prefs is None:
        return False
    return normalize_category_watch_delivery(prefs.delivery) == CATEGORY_WATCH_DELIVERY_DIGEST


@dataclass
class WatchFilter:
    id: str
    name: str
    prefs: WatchPrefs


WATCH_MAX_FILTERS = 5


def watch_filter_auto_name(prefs: WatchPrefs) -> str:
    cats = ", ".join(c["name"] for c in prefs.categories) or "Filter"
    return cats[:60]


def _parse_watch_prefs_dict(data: dict[str, Any]) -> WatchPrefs | None:
    cats_raw = data.get("categories") or []
    categories: list[dict[str, str]] = []
    if isinstance(cats_raw, list):
        for c in cats_raw:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "").strip()
            name = str(c.get("name") or "").strip()
            if cid and name:
                categories.append({"id": cid, "name": name})
    if not categories:
        return None
    min_v = int(data.get("min_viewers") or 0)
    max_raw = data.get("max_viewers")
    max_v = int(max_raw) if max_raw is not None and str(max_raw).strip() != "" else None
    lang = data.get("language")
    language = str(lang).strip().lower() if lang else None
    if language == "":
        language = None
    tags: list[str] = []
    tags_raw = data.get("tags") or []
    if isinstance(tags_raw, list):
        seen: set[str] = set()
        for item in tags_raw:
            tag = str(item or "").strip()
            if not tag:
                continue
            key = tag.lower()
            if key in seen:
                continue
            seen.add(key)
            tags.append(tag)
    return WatchPrefs(
        categories=categories,
        min_viewers=max(0, min_v),
        max_viewers=max_v if max_v is None else max(0, max_v),
        language=language,
        tags=tags,
        exclude_mature=bool(data.get("exclude_mature", True)),
        delivery=normalize_category_watch_delivery(data.get("delivery")),
    )


def parse_watch_prefs(raw: str | None) -> WatchPrefs | None:
    """Legacy single-filter parse (first saved filter, or old JSON shape)."""
    filters = parse_watch_filters(raw)
    return filters[0].prefs if filters else None


def parse_watch_filters(raw: str | None) -> list[WatchFilter]:
    if not raw or not str(raw).strip():
        return []
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    items: list[Any]
    if isinstance(data, dict) and isinstance(data.get("filters"), list):
        items = data["filters"]
    elif isinstance(data, dict) and data.get("categories"):
        # Migrate old single-prefs blob.
        items = [data]
    else:
        return []
    out: list[WatchFilter] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        prefs = _parse_watch_prefs_dict(item)
        if not prefs:
            continue
        fid = str(item.get("id") or "").strip() or secrets.token_hex(4)
        name = str(item.get("name") or "").strip() or watch_filter_auto_name(prefs)
        out.append(WatchFilter(id=fid, name=name[:60], prefs=prefs))
        if len(out) >= WATCH_MAX_FILTERS:
            break
    return out


def dump_watch_prefs(prefs: WatchPrefs) -> str:
    """Legacy: store as a one-item filter list."""
    return dump_watch_filters(
        [WatchFilter(id=secrets.token_hex(4), name=watch_filter_auto_name(prefs), prefs=prefs)]
    )


def dump_category_watch_prefs(prefs: WatchPrefs) -> str:
    """Stable JSON for category-watch subscriptions (no random filter id)."""
    payload: dict[str, Any] = {
        "categories": prefs.categories,
        "min_viewers": prefs.min_viewers,
        "max_viewers": prefs.max_viewers,
        "language": prefs.language,
        "tags": list(prefs.tags),
        "exclude_mature": prefs.exclude_mature,
    }
    delivery = normalize_category_watch_delivery(prefs.delivery)
    if delivery != CATEGORY_WATCH_DELIVERY_REALTIME:
        payload["delivery"] = delivery
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
    )


def parse_category_watch_prefs(raw: str | None) -> WatchPrefs | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return _parse_watch_prefs_dict(data)


# Max Twitch categories in a channel-alert allowlist (live / mid-stream filter).
CATEGORY_FILTER_MAX = 5
CATEGORY_SEARCH_LIMIT = 100
CATEGORY_PICK_PAGE_SIZE = 5


def parse_category_filter(raw: str | None) -> list[dict[str, str]]:
    """Parse subscriptions.category_filter JSON → [{id, name}, …]."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    items: list[Any]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("categories"), list):
        items = data["categories"]
    else:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        name = str(item.get("name") or cid).strip() or cid
        out.append({"id": cid, "name": name})
        if len(out) >= CATEGORY_FILTER_MAX:
            break
    return out


def dump_category_filter(categories: list[dict[str, str]] | None) -> str:
    """Stable JSON for channel-alert category allowlist."""
    cats: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in list(categories or []):
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        name = str(item.get("name") or cid).strip() or cid
        cats.append({"id": cid, "name": name})
        if len(cats) >= CATEGORY_FILTER_MAX:
            break
    if not cats:
        return ""
    return json.dumps(cats, ensure_ascii=False)


def category_filter_id_set(raw: str | None) -> frozenset[str]:
    return frozenset(c["id"] for c in parse_category_filter(raw))


def has_category_filter(sub: object) -> bool:
    raw = getattr(sub, "category_filter", "") or ""
    return bool(parse_category_filter(str(raw)))


def category_filter_allows(sub: object, game_id: str | int | None) -> bool:
    """True if alert may fire for this Helix game_id (empty allowlist = no filter)."""
    raw = getattr(sub, "category_filter", "") or ""
    cats = parse_category_filter(str(raw))
    if not cats:
        return True
    gid = str(game_id or "").strip()
    if not gid:
        return False
    return gid in {c["id"] for c in cats}


@dataclass
class ReleasePlatformPref:
    platform_id: int
    platform_name: str
    date: int
    human: str = ""


@dataclass
class ReleaseWatchPrefs:
    igdb_game_id: int
    game_name: str
    days_before: int = 0
    platforms: list[ReleasePlatformPref] = field(default_factory=list)
    notified_keys: list[str] = field(default_factory=list)
    date_unknown: bool = False
    from_steam_sync: bool = False
    steam_app_id: int | None = None


def release_platform_key(platform_id: int, date: int) -> str:
    return f"{int(platform_id)}:{int(date)}"


def dump_release_watch_prefs(prefs: ReleaseWatchPrefs) -> str:
    payload: dict[str, Any] = {
        "igdb_game_id": int(prefs.igdb_game_id),
        "game_name": prefs.game_name,
        "days_before": max(0, int(prefs.days_before)),
        "platforms": [
            {
                "platform_id": int(p.platform_id),
                "platform_name": p.platform_name,
                "date": int(p.date),
                "human": p.human or "",
            }
            for p in prefs.platforms
        ],
        "notified_keys": list(prefs.notified_keys),
        "date_unknown": bool(prefs.date_unknown),
    }
    if prefs.from_steam_sync:
        payload["from_steam_sync"] = True
    if prefs.steam_app_id is not None:
        payload["steam_app_id"] = int(prefs.steam_app_id)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def parse_release_watch_prefs(raw: str | None) -> ReleaseWatchPrefs | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    gid = int(data.get("igdb_game_id") or 0)
    name = str(data.get("game_name") or "").strip()
    if gid <= 0 or not name:
        return None
    date_unknown = bool(data.get("date_unknown"))
    platforms: list[ReleasePlatformPref] = []
    for item in data.get("platforms") or []:
        if not isinstance(item, dict):
            continue
        try:
            date = int(item.get("date") or 0)
            pid = int(item.get("platform_id") or 0)
        except (TypeError, ValueError):
            continue
        if date <= 0:
            continue
        platforms.append(
            ReleasePlatformPref(
                platform_id=pid,
                platform_name=str(item.get("platform_name") or "").strip() or "—",
                date=date,
                human=str(item.get("human") or "").strip(),
            )
        )
    if not platforms and not date_unknown:
        return None
    keys_raw = data.get("notified_keys") or []
    notified: list[str] = []
    if isinstance(keys_raw, list):
        for k in keys_raw:
            s = str(k or "").strip()
            if s and s not in notified:
                notified.append(s)
    try:
        days = max(0, int(data.get("days_before") or 0))
    except (TypeError, ValueError):
        days = 0
    steam_app_id: int | None = None
    if data.get("steam_app_id") is not None:
        try:
            aid = int(data.get("steam_app_id"))
        except (TypeError, ValueError):
            aid = 0
        if aid > 0:
            steam_app_id = aid
    return ReleaseWatchPrefs(
        igdb_game_id=gid,
        game_name=name,
        days_before=days,
        platforms=platforms,
        notified_keys=notified,
        date_unknown=date_unknown or not platforms,
        from_steam_sync=bool(data.get("from_steam_sync")),
        steam_app_id=steam_app_id,
    )


@dataclass
class GiveawayPlatformPref:
    platform_id: int
    platform_name: str


@dataclass
class GiveawayWatchPrefs:
    igdb_game_id: int
    game_name: str
    platforms: list[GiveawayPlatformPref] = field(default_factory=list)
    notified_keys: list[str] = field(default_factory=list)
    deal_cut_min: int | None = None  # 0..99; None = free giveaways only
    from_steam_sync: bool = False
    steam_app_id: int | None = None


def dump_giveaway_watch_prefs(prefs: GiveawayWatchPrefs) -> str:
    payload: dict[str, Any] = {
        "igdb_game_id": int(prefs.igdb_game_id),
        "game_name": prefs.game_name,
        "platforms": [
            {
                "platform_id": int(p.platform_id),
                "platform_name": p.platform_name,
            }
            for p in prefs.platforms
        ],
        "notified_keys": list(prefs.notified_keys),
    }
    if prefs.deal_cut_min is not None:
        payload["deal_cut_min"] = int(prefs.deal_cut_min)
    if prefs.from_steam_sync:
        payload["from_steam_sync"] = True
    if prefs.steam_app_id is not None:
        payload["steam_app_id"] = int(prefs.steam_app_id)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def parse_giveaway_watch_prefs(raw: str | None) -> GiveawayWatchPrefs | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    gid = int(data.get("igdb_game_id") or 0)
    name = str(data.get("game_name") or "").strip()
    if gid <= 0 or not name:
        return None
    platforms: list[GiveawayPlatformPref] = []
    for item in data.get("platforms") or []:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("platform_id") or 0)
        except (TypeError, ValueError):
            continue
        pname = str(item.get("platform_name") or "").strip() or "—"
        if pid <= 0 and pname == "—":
            continue
        platforms.append(
            GiveawayPlatformPref(platform_id=pid, platform_name=pname)
        )
    keys_raw = data.get("notified_keys") or []
    notified: list[str] = []
    if isinstance(keys_raw, list):
        for k in keys_raw:
            s = str(k or "").strip()
            if s and s not in notified:
                notified.append(s)
    cut: int | None = None
    if "deal_cut_min" in data and data.get("deal_cut_min") is not None:
        try:
            cut_i = int(data.get("deal_cut_min"))
        except (TypeError, ValueError):
            cut_i = -1
        if 0 <= cut_i <= 99:
            cut = cut_i
    steam_app_id: int | None = None
    if data.get("steam_app_id") is not None:
        try:
            aid = int(data.get("steam_app_id"))
        except (TypeError, ValueError):
            aid = 0
        if aid > 0:
            steam_app_id = aid
    return GiveawayWatchPrefs(
        igdb_game_id=gid,
        game_name=name,
        platforms=platforms,
        notified_keys=notified,
        deal_cut_min=cut,
        from_steam_sync=bool(data.get("from_steam_sync")),
        steam_app_id=steam_app_id,
    )


def dump_watch_filters(filters: list[WatchFilter]) -> str:
    payload = {
        "filters": [
            {
                "id": f.id,
                "name": f.name,
                **asdict(f.prefs),
            }
            for f in filters[:WATCH_MAX_FILTERS]
        ]
    }
    return json.dumps(payload, ensure_ascii=False)


@dataclass
class Subscription:
    id: int
    owner_id: int
    twitch_username: str
    twitch_user_id: str
    message_template: str
    dest_type: str
    chat_id: int
    thread_id: int | None
    enabled: bool
    delete_previous: bool
    notify_delete_fail: bool
    disable_link_preview: bool
    strip_name_mentions: bool
    attach_chat_button: bool
    attach_live_remind_button: bool
    custom_buttons: str
    multistream_channels: str
    delay_minutes: int
    suppress_repeat_minutes: int
    schedule_reminder_minutes: int
    schedule_reminder_configured: bool
    notify_on_live: bool
    notify_on_end: bool
    notify_on_category_change: bool
    notify_on_collab: bool = False
    collab_message_template: str = ""
    collab_edit_previous: bool = False
    notify_on_drops: bool = False
    drops_game_id: str = ""
    ignore_keywords: str = ""
    use_global_ignore: bool = False
    category_filter: str = ""
    image_file_id: str | None = None
    image_position: str = ""
    notify_cooldown_until: str | None = None
    last_message_id: int | None = None
    last_companion_message_id: int | None = None
    pinned_message_id: int | None = None
    last_schedule_reminder_segment_id: str | None = None
    last_schedule_reminder_day: str | None = None
    schedule_reminder_block_repeats: bool = False
    from_twitch_sync: bool = False
    paused_for_reauth: bool = False
    from_watch_suggest: bool = False
    sync_user_edited: bool = False
    category_watch_prefs: str = ""
    category_watch_live_ids: str = ""
    category_watch_primed: bool = False
    release_watch_prefs: str = ""
    giveaway_watch_prefs: str = ""
    delete_other_alerts: bool = False
    pin_message: bool = False
    top_donations: bool = False
    top_donations_template: str = ""
    is_demo: bool = False
    trial_paused: bool = False
    delivery_paused: bool = False
    # Bot API button style: "" | primary | success | danger
    button_style: str = ""
    notify_on_schedule_cancel: bool = False
    schedule_cancel_template: str = ""
    schedule_cancel_notified_days: str = "[]"
    use_stream_defaults: bool = False
    repeat_notify_minutes: str = ""
    block_overlap: bool = False
    block_repeat_when_last: bool = False
    # Encrypted Incoming Webhook URL when dest_type == "discord" (else "").
    discord_webhook: str = ""
    # Encrypted HTTPS URL + HMAC secret when dest_type == "webhook" (else "").
    webhook_url: str = ""
    webhook_secret: str = ""
    # Non-Twitch live alerts: youtube|tiktok|vkplay|goodgame|kick (else twitch).
    stream_platform: str = "twitch"
    stream_url: str = ""
    # FACEIT: match alerts (A) and/or Elo enrich on Twitch alerts (B).
    faceit_player_id: str = ""
    faceit_game: str = ""
    faceit_nickname: str = ""
    notify_faceit_match_ready: bool = False
    notify_faceit_match_finished: bool = False
    # JSON: {"matches": {"<match_id>": "<status>", ...}}
    faceit_match_seen: str = ""
    # Telegram alerts sent with disable_notification (no sound).
    disable_notification: bool = False
    # Message text and image were composed by hand ("Ручной шаблон"); the
    # cover-step editor is locked while this is on.
    manual_template: bool = False
    # Hand-written template for the current stream. Empty until the owner replies.
    manual_alert_text: str = ""
    # Stream id that manual_alert_text belongs to. Empty until a live stream binds it.
    manual_alert_stream_id: str = ""
    # Stream-end recap block is appended to the template / manual alert.
    end_stream_stats: bool = False
    # Row creation time as stored by the DB (UTC).
    created_at: str = ""

    def destination_ready(self) -> bool:
        """True when delivery target is complete enough to enable the alert."""
        dest = (self.dest_type or "").strip().lower()
        if dest == "dm":
            return True
        if dest in ("chat", "channel", "group"):
            return int(self.chat_id or 0) != 0
        if dest == "discord":
            return bool(str(self.discord_webhook or "").strip())
        if dest == "webhook":
            return bool(str(self.webhook_url or "").strip())
        if dest == "max":
            # chat_id holds Max user_id for DM delivery.
            return int(self.chat_id or 0) != 0
        if dest == "vk":
            # chat_id = VK community id; webhook_secret = encrypted wall token.
            return int(self.chat_id or 0) != 0 and bool(
                str(self.webhook_secret or "").strip()
            )
        return False


@dataclass(frozen=True)
class DeletedSubscriptionCartItem:
    cart_id: int
    deleted_at: str
    twitch_username: str
    twitch_user_id: str
    alert_type: str = "live"
    # Full restore snapshot — used to render the same details as «Мои подписки».
    snapshot: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PremiumChannel:
    twitch_user_id: str
    twitch_login: str
    display_name: str
    owner_telegram_id: int
    charge_id: str
    paid_at: str
    until_unix: int = 0
    canceled: bool = False

    def is_active(self, now: int | None = None) -> bool:
        import time

        n = int(now) if now is not None else int(time.time())
        return int(self.until_unix or 0) > n


@dataclass(frozen=True)
class ReferralCreditRef:
    referrer_id: int
    invitee_id: int
    charge_id: str
    stars_paid: int
    commission_stars: int


@dataclass(frozen=True)
class PremiumPurchase:
    id: int
    user_id: int
    charge_id: str
    kind: str
    stars: int
    features: str
    until_unix: int
    source: str
    source_feature: str
    paid_at: str
    is_renewal: bool = False
    user_refund: bool = False


@dataclass(frozen=True)
class PremiumGift:
    token: str
    buyer_id: int
    kind: str  # month | year | life
    charge_id: str
    stars: int
    message: str = ""
    image_file_id: str = ""
    status: str = "pending"  # pending | ready | redeemed | revoked
    recipient_id: int = 0
    until_unix: int = 0
    created_at: str = ""
    redeemed_at: str = ""


@dataclass(frozen=True)
class PremiumPromoCode:
    code: str
    discount_percent: int
    valid_from: int
    valid_until: int
    excluded_kinds: str = ""  # comma-separated invoice kinds, e.g. life,gift_life


def alert_type_from_payload(payload: dict[str, Any]) -> str:
    if payload.get("notify_on_drops"):
        return "drops"
    if str(payload.get("faceit_player_id") or "").strip() and (
        payload.get("notify_faceit_match_ready")
        or payload.get("notify_faceit_match_finished")
    ):
        return "faceit_match"
    if str(payload.get("giveaway_watch_prefs") or "").strip():
        return "giveaway_watch"
    if str(payload.get("release_watch_prefs") or "").strip():
        return "release"
    if str(payload.get("category_watch_prefs") or "").strip():
        return "game"
    if payload.get("notify_on_category_change"):
        return "category"
    if payload.get("notify_on_end"):
        return "end"
    reminder = int(payload.get("schedule_reminder_minutes") or 0)
    if reminder > 0 and not payload.get("notify_on_live"):
        return "upcoming"
    return "live"


def migrate_sub_fields_for_alert_type(
    fields: dict[str, Any], new_type: str
) -> dict[str, Any]:
    """Drop unsupported settings and apply defaults when changing alert type."""
    out = dict(fields)
    if new_type == "live":
        out["notify_on_live"] = True
        out["notify_on_end"] = False
        out["notify_on_category_change"] = False
        out["notify_on_drops"] = False
        out["drops_game_id"] = ""
        out["delete_other_alerts"] = False
        out["schedule_reminder_minutes"] = 0
        out["schedule_reminder_configured"] = False
    elif new_type == "category":
        out["notify_on_live"] = False
        out["notify_on_end"] = False
        out["notify_on_category_change"] = True
        out["notify_on_drops"] = False
        out["drops_game_id"] = ""
        out["suppress_repeat_minutes"] = 0
        out["schedule_reminder_minutes"] = 0
        out["schedule_reminder_configured"] = False
        if not out.get("delete_previous"):
            out["delete_other_alerts"] = False
    elif new_type == "end":
        out["notify_on_live"] = False
        out["notify_on_end"] = True
        out["notify_on_category_change"] = False
        out["notify_on_drops"] = False
        out["drops_game_id"] = ""
        out["delete_other_alerts"] = False
        out["suppress_repeat_minutes"] = 0
        out["schedule_reminder_minutes"] = 0
        out["schedule_reminder_configured"] = False
    elif new_type == "upcoming":
        out["notify_on_live"] = False
        out["notify_on_end"] = False
        out["notify_on_category_change"] = False
        out["notify_on_drops"] = False
        out["drops_game_id"] = ""
        out["delete_other_alerts"] = False
        out["suppress_repeat_minutes"] = 0
        out["delay_minutes"] = 0
        if not out.get("schedule_reminder_configured"):
            out["schedule_reminder_minutes"] = 0
            out["schedule_reminder_configured"] = False
    elif new_type == "drops":
        out["notify_on_live"] = False
        out["notify_on_end"] = False
        out["notify_on_category_change"] = False
        out["notify_on_drops"] = True
        out["delete_other_alerts"] = False
        out["suppress_repeat_minutes"] = 0
        out["delay_minutes"] = 0
        out["schedule_reminder_minutes"] = 0
        out["schedule_reminder_configured"] = False
        out["attach_live_remind_button"] = False
        out["notify_on_schedule_cancel"] = False
        out["schedule_cancel_template"] = ""
        out["category_watch_prefs"] = ""
        out["notify_faceit_match_ready"] = False
        out["notify_faceit_match_finished"] = False
    elif new_type == "faceit_match":
        out["notify_on_live"] = False
        out["notify_on_end"] = False
        out["notify_on_category_change"] = False
        out["notify_on_drops"] = False
        out["drops_game_id"] = ""
        out["delete_other_alerts"] = False
        out["suppress_repeat_minutes"] = 0
        out["schedule_reminder_minutes"] = 0
        out["schedule_reminder_configured"] = False
        out["attach_live_remind_button"] = False
        out["notify_on_schedule_cancel"] = False
        out["schedule_cancel_template"] = ""
        out["category_watch_prefs"] = ""
        out["multistream_channels"] = "[]"
        if not out.get("notify_faceit_match_ready") and not out.get(
            "notify_faceit_match_finished"
        ):
            out["notify_faceit_match_ready"] = True
            out["notify_faceit_match_finished"] = True
    else:
        return out

    dest = str(out.get("dest_type") or "dm")
    if dest == "dm":
        out["delete_previous"] = False
        out["notify_delete_fail"] = False
        out["delete_other_alerts"] = False
        out["pin_message"] = False
        out["block_overlap"] = False
        out["block_repeat_when_last"] = False
        out["discord_webhook"] = ""
        out["webhook_url"] = ""
        out["webhook_secret"] = ""
    elif dest == "discord":
        out["chat_id"] = 0
        out["thread_id"] = None
        out["pin_message"] = False
        out["block_overlap"] = False
        out["block_repeat_when_last"] = False
        out["webhook_url"] = ""
        out["webhook_secret"] = ""
    elif dest == "webhook":
        out["chat_id"] = 0
        out["thread_id"] = None
        out["pin_message"] = False
        out["delete_previous"] = False
        out["notify_delete_fail"] = False
        out["delete_other_alerts"] = False
        out["block_overlap"] = False
        out["block_repeat_when_last"] = False
        out["discord_webhook"] = ""
    elif dest == "vk":
        out["thread_id"] = None
        out["pin_message"] = False
        out["delete_previous"] = False
        out["notify_delete_fail"] = False
        out["delete_other_alerts"] = False
        out["block_overlap"] = False
        out["block_repeat_when_last"] = False
        out["discord_webhook"] = ""
        out["webhook_url"] = ""
        # webhook_secret keeps the encrypted VK community wall token.
    else:
        out["discord_webhook"] = ""
        out["webhook_url"] = ""
        out["webhook_secret"] = ""
    out["notify_delete_fail"] = bool(out.get("delete_previous"))
    if not out.get("notify_on_category_change") or not out.get("delete_previous"):
        out["delete_other_alerts"] = False
    if new_type != "upcoming":
        out["attach_live_remind_button"] = False
        out["notify_on_schedule_cancel"] = False
        out["schedule_cancel_template"] = ""
        out["schedule_reminder_block_repeats"] = False
    if new_type != "end":
        out["top_donations"] = False
        out["top_donations_template"] = ""
    if new_type not in ("live", "category"):
        out["category_filter"] = ""
    if new_type != "live":
        out["repeat_notify_minutes"] = ""
        out["block_overlap"] = False
        out["block_repeat_when_last"] = False
        out["notify_on_collab"] = False
        out["collab_message_template"] = ""
        out["collab_edit_previous"] = False
    return out


def _cart_item_from_row(row_id: int, deleted_at: object, subscription_json: object) -> DeletedSubscriptionCartItem:
    try:
        payload = json.loads(subscription_json or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return DeletedSubscriptionCartItem(
        cart_id=int(row_id),
        deleted_at=str(deleted_at),
        twitch_username=str(payload.get("twitch_username") or ""),
        twitch_user_id=str(payload.get("twitch_user_id") or ""),
        alert_type=alert_type_from_payload(payload),
        snapshot=dict(payload),
    )


def subscription_from_cart_snapshot(
    payload: dict[str, Any] | None,
    *,
    sub_id: int = 0,
    owner_id: int = 0,
) -> Subscription:
    """Build a display/restore Subscription from a cart snapshot dict."""
    p = payload if isinstance(payload, dict) else {}
    thread_raw = p.get("thread_id")
    try:
        thread_id = int(thread_raw) if thread_raw not in (None, "") else None
    except (TypeError, ValueError):
        thread_id = None
    return Subscription(
        id=int(sub_id),
        owner_id=int(owner_id),
        twitch_username=str(p.get("twitch_username") or ""),
        twitch_user_id=str(p.get("twitch_user_id") or ""),
        message_template=str(p.get("message_template") or ""),
        dest_type=str(p.get("dest_type") or "dm"),
        chat_id=int(p.get("chat_id") or owner_id or 0),
        thread_id=thread_id,
        enabled=bool(p.get("enabled", True)),
        delete_previous=bool(p.get("delete_previous")),
        notify_delete_fail=bool(p.get("notify_delete_fail")),
        disable_link_preview=bool(p.get("disable_link_preview")),
        disable_notification=bool(p.get("disable_notification")),
        manual_template=bool(p.get("manual_template")),
        manual_alert_text=str(p.get("manual_alert_text") or ""),
        manual_alert_stream_id=str(p.get("manual_alert_stream_id") or ""),
        end_stream_stats=bool(p.get("end_stream_stats")),
        strip_name_mentions=bool(p.get("strip_name_mentions")),
        attach_chat_button=bool(p.get("attach_chat_button")),
        attach_live_remind_button=bool(p.get("attach_live_remind_button")),
        custom_buttons=str(p.get("custom_buttons") or "[]"),
        multistream_channels=str(p.get("multistream_channels") or "[]"),
        delay_minutes=int(p.get("delay_minutes") or 0),
        suppress_repeat_minutes=int(p.get("suppress_repeat_minutes") or 0),
        schedule_reminder_minutes=int(p.get("schedule_reminder_minutes") or 0),
        schedule_reminder_configured=bool(p.get("schedule_reminder_configured")),
        notify_on_live=bool(p.get("notify_on_live", True)),
        notify_on_end=bool(p.get("notify_on_end")),
        notify_on_category_change=bool(p.get("notify_on_category_change")),
        notify_on_collab=bool(p.get("notify_on_collab")),
        collab_message_template=str(p.get("collab_message_template") or ""),
        collab_edit_previous=bool(p.get("collab_edit_previous")),
        notify_on_drops=bool(p.get("notify_on_drops")),
        drops_game_id=str(p.get("drops_game_id") or ""),
        ignore_keywords=str(p.get("ignore_keywords") or ""),
        use_global_ignore=bool(p.get("use_global_ignore")),
        category_filter=str(p.get("category_filter") or ""),
        image_file_id=p.get("image_file_id") or None,
        image_position=str(p.get("image_position") or ""),
        schedule_reminder_block_repeats=bool(
            p.get("schedule_reminder_block_repeats")
        ),
        from_twitch_sync=bool(p.get("from_twitch_sync")),
        from_watch_suggest=bool(p.get("from_watch_suggest")),
        category_watch_prefs=str(p.get("category_watch_prefs") or ""),
        release_watch_prefs=str(p.get("release_watch_prefs") or ""),
        giveaway_watch_prefs=str(p.get("giveaway_watch_prefs") or ""),
        delete_other_alerts=bool(p.get("delete_other_alerts")),
        pin_message=bool(p.get("pin_message")),
        top_donations=bool(p.get("top_donations")),
        top_donations_template=str(p.get("top_donations_template") or ""),
        is_demo=bool(p.get("is_demo")),
        button_style=str(p.get("button_style") or ""),
        notify_on_schedule_cancel=bool(p.get("notify_on_schedule_cancel")),
        schedule_cancel_template=str(p.get("schedule_cancel_template") or ""),
        use_stream_defaults=bool(p.get("use_stream_defaults")),
        repeat_notify_minutes=str(p.get("repeat_notify_minutes") or ""),
        block_overlap=bool(p.get("block_overlap")),
        block_repeat_when_last=bool(p.get("block_repeat_when_last")),
        discord_webhook=str(p.get("discord_webhook") or ""),
        webhook_url=str(p.get("webhook_url") or ""),
        webhook_secret=str(p.get("webhook_secret") or ""),
    )


def is_category_watch_sub(sub: Subscription) -> bool:
    return bool((getattr(sub, "category_watch_prefs", "") or "").strip())


def is_release_watch_sub(sub: Subscription) -> bool:
    return bool((getattr(sub, "release_watch_prefs", "") or "").strip())


def is_giveaway_watch_sub(sub: Subscription) -> bool:
    return bool((getattr(sub, "giveaway_watch_prefs", "") or "").strip())


def is_drops_sub(sub: Subscription) -> bool:
    return bool(getattr(sub, "notify_on_drops", False)) and bool(
        (getattr(sub, "drops_game_id", "") or "").strip()
    )


def is_faceit_match_sub(sub: Subscription) -> bool:
    return bool((getattr(sub, "faceit_player_id", "") or "").strip()) and (
        bool(getattr(sub, "notify_faceit_match_ready", False))
        or bool(getattr(sub, "notify_faceit_match_finished", False))
    )


def _subscription_cart_snapshot(sub: Subscription) -> dict[str, Any]:
    """Snapshot payload for restore.

    Kept intentionally limited to what `add_subscription()` can materialize.
    """

    return {
        "twitch_username": sub.twitch_username,
        "twitch_user_id": sub.twitch_user_id,
        "message_template": sub.message_template,
        "dest_type": sub.dest_type,
        "chat_id": sub.chat_id,
        "thread_id": sub.thread_id,
        "discord_webhook": str(getattr(sub, "discord_webhook", "") or ""),
        "webhook_url": str(getattr(sub, "webhook_url", "") or ""),
        "webhook_secret": str(getattr(sub, "webhook_secret", "") or ""),
        "delete_previous": bool(sub.delete_previous),
        "notify_delete_fail": bool(sub.notify_delete_fail),
        "disable_link_preview": bool(sub.disable_link_preview),
        "disable_notification": bool(getattr(sub, "disable_notification", False)),
        "manual_template": bool(getattr(sub, "manual_template", False)),
        "end_stream_stats": bool(getattr(sub, "end_stream_stats", False)),
        "strip_name_mentions": bool(sub.strip_name_mentions),
        "attach_chat_button": bool(sub.attach_chat_button),
        "attach_live_remind_button": bool(sub.attach_live_remind_button),
        "custom_buttons": sub.custom_buttons or "[]",
        "multistream_channels": getattr(sub, "multistream_channels", None) or "[]",
        "button_style": str(getattr(sub, "button_style", "") or ""),
        "delay_minutes": int(sub.delay_minutes),
        "suppress_repeat_minutes": int(sub.suppress_repeat_minutes),
        "repeat_notify_minutes": str(
            getattr(sub, "repeat_notify_minutes", "") or ""
        ),
        "block_overlap": bool(getattr(sub, "block_overlap", False)),
        "block_repeat_when_last": bool(
            getattr(sub, "block_repeat_when_last", False)
        ),
        "schedule_reminder_minutes": int(sub.schedule_reminder_minutes),
        "schedule_reminder_configured": bool(sub.schedule_reminder_configured),
        "schedule_reminder_block_repeats": bool(
            getattr(sub, "schedule_reminder_block_repeats", False)
        ),
        "notify_on_schedule_cancel": bool(
            getattr(sub, "notify_on_schedule_cancel", False)
        ),
        "schedule_cancel_template": str(
            getattr(sub, "schedule_cancel_template", "") or ""
        ),
        "ignore_keywords": sub.ignore_keywords or "",
        "use_global_ignore": bool(sub.use_global_ignore),
        "category_filter": getattr(sub, "category_filter", "") or "",
        "image_file_id": sub.image_file_id,
        "image_position": sub.image_position or "",
        "enabled": bool(sub.enabled),
        "from_twitch_sync": bool(sub.from_twitch_sync),
        "from_watch_suggest": bool(sub.from_watch_suggest),
        "category_watch_prefs": sub.category_watch_prefs or "",
        "release_watch_prefs": sub.release_watch_prefs or "",
        "giveaway_watch_prefs": getattr(sub, "giveaway_watch_prefs", "") or "",
        "notify_on_live": bool(sub.notify_on_live),
        "notify_on_end": bool(sub.notify_on_end),
        "notify_on_category_change": bool(sub.notify_on_category_change),
        "notify_on_collab": bool(getattr(sub, "notify_on_collab", False)),
        "collab_message_template": str(
            getattr(sub, "collab_message_template", "") or ""
        ),
        "collab_edit_previous": bool(getattr(sub, "collab_edit_previous", False)),
        "notify_on_drops": bool(sub.notify_on_drops),
        "drops_game_id": sub.drops_game_id or "",
        "faceit_player_id": str(getattr(sub, "faceit_player_id", "") or ""),
        "faceit_game": str(getattr(sub, "faceit_game", "") or ""),
        "faceit_nickname": str(getattr(sub, "faceit_nickname", "") or ""),
        "notify_faceit_match_ready": bool(
            getattr(sub, "notify_faceit_match_ready", False)
        ),
        "notify_faceit_match_finished": bool(
            getattr(sub, "notify_faceit_match_finished", False)
        ),
        "faceit_match_seen": str(getattr(sub, "faceit_match_seen", "") or ""),
        "delete_other_alerts": bool(sub.delete_other_alerts),
        "pin_message": bool(sub.pin_message),
        "top_donations": bool(getattr(sub, "top_donations", False)),
        "top_donations_template": str(getattr(sub, "top_donations_template", "") or ""),
        "is_demo": bool(sub.is_demo),
        "use_stream_defaults": bool(getattr(sub, "use_stream_defaults", False)),
    }


@dataclass
class ScheduledBroadcast:
    id: int
    msg_type: str
    text: str
    scheduled_at: str
    created_by: int
    recipient_ids: str = ""
    sent_utc_offsets: str = ""
    sent_count: int = 0
    sent_at: str | None = None
    pin_message: bool = False


BROADCAST_RETENTION_DAYS = 30


@dataclass
class PendingAlertJob:
    job_name: str
    kind: str
    sub_id: int
    due_at: str
    payload: dict


@dataclass
class AiClipsJob:
    id: int
    owner_id: int
    vod_id: str
    vod_title: str
    status: str
    peaks_json: str = ""
    clips_json: str = ""
    error: str = ""
    progress_pct: int = 0
    created_at: str = ""
    updated_at: str = ""


@dataclass
class ClipCompilationJob:
    id: int
    owner_id: int
    period: str
    status: str
    token: str = ""
    path: str = ""
    error: str = ""
    progress_pct: int = 0
    expires_at: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass
class AiClipsAuto:
    owner_id: int
    enabled: bool = False
    twitch_user_id: str = ""
    last_vod_id: str = ""
    updated_at: str = ""


@dataclass
class TwitchSync:
    owner_id: int
    twitch_user_id: str
    refresh_token: str
    period_days: int
    next_sync_at: str
    last_sync_at: str | None
    needs_reauth: bool = False


@dataclass
class SteamSync:
    """Periodic Steam library import (GaugeDB) for giveaway/release watches."""

    owner_id: int
    steam_id: str
    period_days: int
    next_sync_at: str
    last_sync_at: str | None
    sync_giveaways: bool = False
    sync_releases: bool = False


@dataclass
class WhisperAlert:
    owner_id: int
    enabled: bool
    twitch_user_id: str
    twitch_login: str
    refresh_token: str
    eventsub_id: str
    paused_for_reauth: bool = False


@dataclass
class CollabAlert:
    owner_id: int
    enabled: bool
    twitch_user_id: str
    twitch_login: str
    refresh_token: str
    eventsub_id: str
    paused_for_reauth: bool = False


@dataclass
class ChatAuth:
    owner_id: int
    twitch_user_id: str
    twitch_login: str
    refresh_token: str


@dataclass
class AudioWatch:
    owner_id: int
    enabled: bool
    dest: str
    pair_hash: str
    pair_token: str
    last_problem: str
    last_seen_at: int
    agent_status: str
    alert_message_ids: str = ""


@dataclass
class DropsAuth:
    owner_id: int
    twitch_user_id: str
    twitch_login: str
    refresh_token: str
    digest_enabled: bool = False
    access_token: str = ""
    access_expires_at: int = 0


# Sentinel for upsert_giveaways_prefs: omit means keep existing deal_cut_min.
DEAL_CUT_UNSET = object()


@dataclass
class GiveawaysPrefs:
    owner_id: int
    stores: list[str]
    platforms: list[str]
    digest_enabled: bool = False
    first_digest_sent: bool = False
    last_digest_at: int = 0
    deal_cut_min: int | None = None  # 0..99; None = free giveaways only


@dataclass
class FaceitPrefs:
    """Per-user FACEIT championship digest prefs (path C)."""

    owner_id: int
    game: str = "cs2"
    digest_enabled: bool = False
    notified_ids: list[str] | None = None
    last_digest_at: int = 0

    def __post_init__(self) -> None:
        if self.notified_ids is None:
            self.notified_ids = []


@dataclass
class GiveawayCatalogEntry:
    """Enriched giveaway row from the daily catalog snapshot."""

    source: str
    external_id: str
    title: str
    store_id: str
    platform_ids: tuple[str, ...]
    claim_url: str
    start_at: str
    end_at: str
    description: str
    image_url: str
    dedupe_key: str
    igdb_id: int | None
    name: str
    year: str
    publisher: str
    developer: str
    summary: str
    cover_url: str
    refreshed_at: int = 0
    cut: int | None = None  # ITAD deal discount %; None for free giveaways


def giveaway_entry_to_jsonable(entry: GiveawayCatalogEntry) -> dict[str, Any]:
    return {
        "source": entry.source,
        "external_id": entry.external_id,
        "title": entry.title,
        "store_id": entry.store_id,
        "platform_ids": list(entry.platform_ids),
        "claim_url": entry.claim_url,
        "start_at": entry.start_at,
        "end_at": entry.end_at,
        "description": entry.description,
        "image_url": entry.image_url,
        "dedupe_key": entry.dedupe_key,
        "igdb_id": entry.igdb_id,
        "name": entry.name,
        "year": entry.year,
        "publisher": entry.publisher,
        "developer": entry.developer,
        "summary": entry.summary,
        "cover_url": entry.cover_url,
        "refreshed_at": int(entry.refreshed_at or 0),
        "cut": entry.cut,
    }


def giveaway_entry_from_jsonable(raw: Any) -> GiveawayCatalogEntry | None:
    if not isinstance(raw, dict):
        return None
    source = str(raw.get("source") or "").strip()
    external_id = str(raw.get("external_id") or "").strip()
    if not source or not external_id:
        return None
    plats_raw = raw.get("platform_ids") or []
    plats = tuple(
        str(p) for p in (plats_raw if isinstance(plats_raw, list) else [])
    )
    igdb_raw = raw.get("igdb_id")
    igdb_id = int(igdb_raw) if igdb_raw is not None else None
    if igdb_id is not None and igdb_id <= 0:
        igdb_id = None
    cut_raw = raw.get("cut")
    cut: int | None
    try:
        cut = int(cut_raw) if cut_raw is not None else None
    except (TypeError, ValueError):
        cut = None
    if cut is not None and not (0 <= cut <= 100):
        cut = None
    return GiveawayCatalogEntry(
        source=source,
        external_id=external_id,
        title=str(raw.get("title") or ""),
        store_id=str(raw.get("store_id") or ""),
        platform_ids=plats,
        claim_url=str(raw.get("claim_url") or ""),
        start_at=str(raw.get("start_at") or ""),
        end_at=str(raw.get("end_at") or ""),
        description=str(raw.get("description") or ""),
        image_url=str(raw.get("image_url") or ""),
        dedupe_key=str(raw.get("dedupe_key") or ""),
        igdb_id=igdb_id,
        name=str(raw.get("name") or ""),
        year=str(raw.get("year") or ""),
        publisher=str(raw.get("publisher") or ""),
        developer=str(raw.get("developer") or ""),
        summary=str(raw.get("summary") or ""),
        cover_url=str(raw.get("cover_url") or ""),
        refreshed_at=int(raw.get("refreshed_at") or 0),
        cut=cut,
    )


def giveaway_entries_to_json(entries: list[GiveawayCatalogEntry]) -> str:
    return json.dumps(
        [giveaway_entry_to_jsonable(e) for e in entries],
        ensure_ascii=False,
    )


def giveaway_entries_from_json(raw: str | None) -> list[GiveawayCatalogEntry]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[GiveawayCatalogEntry] = []
    for item in data:
        entry = giveaway_entry_from_jsonable(item)
        if entry is not None:
            out.append(entry)
    return out


@dataclass
class DonationAlertsAuth:
    owner_id: int
    da_user_id: str
    da_code: str
    refresh_token: str
    access_token: str = ""
    access_expires_at: int = 0


@dataclass
class FollowMonitor:
    owner_id: int
    enabled: bool
    twitch_user_id: str
    twitch_login: str
    refresh_token: str
    next_sync_at: str | None
    last_sync_at: str | None
    needs_reauth: bool = False
    baseline_done: bool = False
    notify_follow: bool = False
    notify_unfollow: bool = False
    notify_live: bool = False
    eventsub_id: str = ""


@dataclass
class ChannelStatsTrack:
    owner_id: int
    enabled: bool
    twitch_user_id: str
    twitch_login: str
    display_name: str
    linked_at: str | None
    last_sample_at: str | None


@dataclass
class ChannelStatsSample:
    id: int
    owner_id: int
    sampled_at: str
    viewer_count: int
    game_id: str
    game_name: str
    stream_id: str


@dataclass
class StreamCategoryMark:
    """One observed stream category (game) start/change during a broadcast.

    Recorded by the stream poller for every tracked login; Proxy VOD uses
    the marks of one broadcast (stream_id) as player chapters. Rows are
    pruned after 60 days (the max Twitch VOD availability window).
    """

    id: int
    twitch_user_id: str
    login: str
    stream_id: str
    kind: str  # "start" | "change"
    game_id: str
    game_name: str
    prev_game_name: str
    marked_at: str


@dataclass
class VodProxyLink:
    """One generated Proxy VOD player link (24h signed page token).

    Stored so the Proxy VOD screen can list the user's still-active
    links; expired rows are pruned on read/write.
    """

    id: int
    user_id: int
    vod_id: str
    title: str
    token: str
    created_at: int
    expires_at: int


@dataclass
class MaxUser:
    max_user_id: int
    username: str
    lang: str
    created_at: str


@dataclass
class MaxDestination:
    id: int
    max_user_id: int
    kind: str
    chat_id: int | None
    public_id: str
    webhook_secret: str
    enabled: bool
    created_at: str


@dataclass
class MaxLinkCode:
    code: str
    max_user_id: int
    dest_id: int
    expires_at: str
    consumed_at: str | None


def _row_to_max_user(row: Any) -> MaxUser:
    return MaxUser(
        max_user_id=int(row["max_user_id"]),
        username=str(row["username"] or ""),
        lang=str(row["lang"] or ""),
        created_at=str(row["created_at"] or ""),
    )


def _row_to_max_destination(row: Any) -> MaxDestination:
    chat_raw = row["chat_id"]
    return MaxDestination(
        id=int(row["id"]),
        max_user_id=int(row["max_user_id"]),
        kind=str(row["kind"] or "dm"),
        chat_id=int(chat_raw) if chat_raw is not None else None,
        public_id=str(row["public_id"] or ""),
        webhook_secret=str(row["webhook_secret"] or ""),
        enabled=bool(row["enabled"]),
        created_at=str(row["created_at"] or ""),
    )


def _row_to_max_link_code(row: Any) -> MaxLinkCode:
    consumed = row["consumed_at"]
    return MaxLinkCode(
        code=str(row["code"] or ""),
        max_user_id=int(row["max_user_id"]),
        dest_id=int(row["dest_id"]),
        expires_at=str(row["expires_at"] or ""),
        consumed_at=str(consumed) if consumed else None,
    )


@dataclass
class FollowMonitorFollower:
    owner_id: int
    twitch_user_id: str
    login: str
    display_name: str
    followed_at: str


@dataclass
class FollowMonitorEvent:
    id: int
    owner_id: int
    event_type: str
    twitch_user_id: str
    login: str
    display_name: str
    detected_at: str


def _scheduled_broadcast_from_row(row: Any) -> ScheduledBroadcast:
    scheduled_at = row["scheduled_at"]
    if scheduled_at is not None and not isinstance(scheduled_at, str):
        scheduled_at = scheduled_at.isoformat()
    try:
        recipient_ids = str(row["recipient_ids"] or "")
    except (KeyError, IndexError, TypeError):
        recipient_ids = ""
    try:
        sent_utc_offsets = str(row["sent_utc_offsets"] or "")
    except (KeyError, IndexError, TypeError):
        sent_utc_offsets = ""
    try:
        sent_count = int(row["sent_count"] or 0)
    except (KeyError, IndexError, TypeError):
        sent_count = 0
    try:
        sent_at = row["sent_at"]
        if sent_at is not None and not isinstance(sent_at, str):
            sent_at = sent_at.isoformat()
        sent_at = str(sent_at) if sent_at else None
    except (KeyError, IndexError, TypeError):
        sent_at = None
    try:
        pin_message = bool(row["pin_message"])
    except (KeyError, IndexError, TypeError):
        pin_message = False
    return ScheduledBroadcast(
        id=int(row["id"]),
        msg_type=str(row["msg_type"]),
        text=str(row["text"]),
        scheduled_at=str(scheduled_at),
        created_by=int(row["created_by"]),
        recipient_ids=recipient_ids,
        sent_utc_offsets=sent_utc_offsets,
        sent_count=sent_count,
        sent_at=sent_at,
        pin_message=pin_message,
    )


def _row_to_twitch_sync(row: Any) -> TwitchSync:
    last = row["last_sync_at"]
    if last is not None and not isinstance(last, str):
        last = last.isoformat()
    next_at = row["next_sync_at"]
    if next_at is not None and not isinstance(next_at, str):
        next_at = next_at.isoformat()
    return TwitchSync(
        owner_id=int(row["owner_id"]),
        twitch_user_id=str(row["twitch_user_id"]),
        refresh_token=str(row["refresh_token"]),
        period_days=int(row["period_days"]),
        next_sync_at=str(next_at),
        last_sync_at=str(last) if last else None,
        needs_reauth=bool(row["needs_reauth"]) if "needs_reauth" in row.keys() else False,
    )


def _row_to_steam_sync(row: Any) -> SteamSync:
    last = row["last_sync_at"]
    if last is not None and not isinstance(last, str):
        last = last.isoformat()
    next_at = row["next_sync_at"]
    if next_at is not None and not isinstance(next_at, str):
        next_at = next_at.isoformat()
    keys = row.keys() if hasattr(row, "keys") else ()
    return SteamSync(
        owner_id=int(row["owner_id"]),
        steam_id=str(row["steam_id"] or ""),
        period_days=int(row["period_days"]),
        next_sync_at=str(next_at),
        last_sync_at=str(last) if last else None,
        sync_giveaways=bool(row["sync_giveaways"]) if "sync_giveaways" in keys else False,
        sync_releases=bool(row["sync_releases"]) if "sync_releases" in keys else False,
    )


def _row_to_whisper_alert(row: Any) -> WhisperAlert:
    return WhisperAlert(
        owner_id=int(row["owner_id"]),
        enabled=bool(row["enabled"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        twitch_login=str(row["twitch_login"] or ""),
        refresh_token=str(row["refresh_token"] or ""),
        eventsub_id=str(row["eventsub_id"] or ""),
        paused_for_reauth=(
            bool(row["paused_for_reauth"]) if "paused_for_reauth" in row.keys() else False
        ),
    )


def _row_to_collab_alert(row: Any) -> CollabAlert:
    return CollabAlert(
        owner_id=int(row["owner_id"]),
        enabled=bool(row["enabled"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        twitch_login=str(row["twitch_login"] or ""),
        refresh_token=str(row["refresh_token"] or ""),
        eventsub_id=str(row["eventsub_id"] or ""),
        paused_for_reauth=(
            bool(row["paused_for_reauth"]) if "paused_for_reauth" in row.keys() else False
        ),
    )


def _row_to_chat_auth(row: Any) -> ChatAuth:
    return ChatAuth(
        owner_id=int(row["owner_id"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        twitch_login=str(row["twitch_login"] or ""),
        refresh_token=str(row["refresh_token"] or ""),
    )


def _row_to_audio_watch(row: Any) -> AudioWatch:
    return AudioWatch(
        owner_id=int(row["owner_id"]),
        enabled=bool(row["enabled"]),
        dest=str(row["dest"] or "telegram"),
        pair_hash=str(row["pair_hash"] or ""),
        pair_token=str(row["pair_token"] or ""),
        last_problem=str(row["last_problem"] or ""),
        last_seen_at=int(row["last_seen_at"] or 0),
        agent_status=str(row["agent_status"] or ""),
        alert_message_ids=str(
            row["alert_message_ids"] if "alert_message_ids" in row.keys() else ""
        ),
    )


def _row_to_follow_monitor(row: Any) -> FollowMonitor:
    next_at = row["next_sync_at"] if "next_sync_at" in row.keys() else None
    last = row["last_sync_at"] if "last_sync_at" in row.keys() else None
    if next_at is not None and not isinstance(next_at, str):
        next_at = next_at.isoformat()
    if last is not None and not isinstance(last, str):
        last = last.isoformat()
    return FollowMonitor(
        owner_id=int(row["owner_id"]),
        enabled=bool(row["enabled"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        twitch_login=str(row["twitch_login"] or ""),
        refresh_token=str(row["refresh_token"] or ""),
        next_sync_at=str(next_at) if next_at else None,
        last_sync_at=str(last) if last else None,
        needs_reauth=bool(row["needs_reauth"]) if "needs_reauth" in row.keys() else False,
        baseline_done=bool(row["baseline_done"]) if "baseline_done" in row.keys() else False,
        notify_follow=bool(row["notify_follow"]) if "notify_follow" in row.keys() else False,
        notify_unfollow=(
            bool(row["notify_unfollow"]) if "notify_unfollow" in row.keys() else False
        ),
        notify_live=bool(row["notify_live"]) if "notify_live" in row.keys() else False,
        eventsub_id=(
            str(row["eventsub_id"] or "") if "eventsub_id" in row.keys() else ""
        ),
    )


def _row_to_channel_stats_track(row: Any) -> ChannelStatsTrack:
    linked = row["linked_at"] if "linked_at" in row.keys() else None
    last = row["last_sample_at"] if "last_sample_at" in row.keys() else None
    if linked is not None and not isinstance(linked, str):
        linked = linked.isoformat()
    if last is not None and not isinstance(last, str):
        last = last.isoformat()
    return ChannelStatsTrack(
        owner_id=int(row["owner_id"]),
        enabled=bool(row["enabled"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        twitch_login=str(row["twitch_login"] or ""),
        display_name=str(row["display_name"] or ""),
        linked_at=str(linked) if linked else None,
        last_sample_at=str(last) if last else None,
    )


def _row_to_stream_category_mark(row: Any) -> StreamCategoryMark:
    marked = row["marked_at"]
    if marked is not None and not isinstance(marked, str):
        marked = marked.isoformat()
    return StreamCategoryMark(
        id=int(row["id"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        login=str(row["login"] or ""),
        stream_id=str(row["stream_id"] or ""),
        kind=str(row["kind"] or ""),
        game_id=str(row["game_id"] or ""),
        game_name=str(row["game_name"] or ""),
        prev_game_name=str(row["prev_game_name"] or ""),
        marked_at=str(marked or ""),
    )


def _row_to_vod_proxy_link(row: Any) -> VodProxyLink:
    return VodProxyLink(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        vod_id=str(row["vod_id"] or ""),
        title=str(row["title"] or ""),
        token=str(row["token"] or ""),
        created_at=int(row["created_at"] or 0),
        expires_at=int(row["expires_at"] or 0),
    )


def _row_to_channel_stats_sample(row: Any) -> ChannelStatsSample:
    sampled = row["sampled_at"]
    if sampled is not None and not isinstance(sampled, str):
        sampled = sampled.isoformat()
    return ChannelStatsSample(
        id=int(row["id"]),
        owner_id=int(row["owner_id"]),
        sampled_at=str(sampled or ""),
        viewer_count=int(row["viewer_count"] or 0),
        game_id=str(row["game_id"] or ""),
        game_name=str(row["game_name"] or ""),
        stream_id=str(row["stream_id"] or ""),
    )


def _row_to_follow_monitor_follower(row: Any) -> FollowMonitorFollower:
    followed = row["followed_at"]
    if followed is not None and not isinstance(followed, str):
        followed = followed.isoformat()
    return FollowMonitorFollower(
        owner_id=int(row["owner_id"]),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        login=str(row["login"] or ""),
        display_name=str(row["display_name"] or ""),
        followed_at=str(followed or ""),
    )


def _row_to_follow_monitor_event(row: Any) -> FollowMonitorEvent:
    detected = row["detected_at"]
    if detected is not None and not isinstance(detected, str):
        detected = detected.isoformat()
    return FollowMonitorEvent(
        id=int(row["id"]),
        owner_id=int(row["owner_id"]),
        event_type=str(row["event_type"] or ""),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        login=str(row["login"] or ""),
        display_name=str(row["display_name"] or ""),
        detected_at=str(detected or ""),
    )


def _row_to_referral_withdrawal(row: Any) -> ReferralWithdrawal:
    created = row["created_at"]
    if created is not None and not isinstance(created, str):
        created = created.isoformat()
    resolved = row["resolved_at"]
    if resolved is not None and not isinstance(resolved, str):
        resolved = resolved.isoformat()
    return ReferralWithdrawal(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        amount=int(row["amount"]),
        status=str(row["status"]),
        created_at=str(created or ""),
        resolved_at=str(resolved) if resolved else None,
    )


def _row_to_alert_history(row: Any) -> AlertHistoryEntry:
    sent = row["sent_at"]
    if sent is not None and not isinstance(sent, str):
        sent = sent.isoformat()
    sub_id = row["subscription_id"]
    keys = set(row.keys())
    message_text = ""
    if "message_text" in keys and row["message_text"] is not None:
        message_text = str(row["message_text"])
    offset = None
    if "vod_offset_seconds" in keys and row["vod_offset_seconds"] is not None:
        offset = int(row["vod_offset_seconds"])
    viewed = False
    if "viewed" in keys and row["viewed"] is not None:
        viewed = bool(int(row["viewed"]))
    return AlertHistoryEntry(
        id=int(row["id"]),
        owner_id=int(row["owner_id"]),
        subscription_id=int(sub_id) if sub_id is not None else None,
        twitch_username=str(row["twitch_username"] or ""),
        alert_type=str(row["alert_type"] or ""),
        message_text=message_text,
        sent_at=str(sent or ""),
        twitch_user_id=str(row["twitch_user_id"] or "") if "twitch_user_id" in keys else "",
        stream_id=str(row["stream_id"] or "") if "stream_id" in keys else "",
        vod_id=str(row["vod_id"] or "") if "vod_id" in keys else "",
        vod_offset_seconds=offset,
        viewed=viewed,
    )


def _row_to_alert_delivery_log(row: Any) -> AlertDeliveryLogEntry:
    sent = row["sent_at"]
    if sent is not None and not isinstance(sent, str):
        sent = sent.isoformat()
    sub_id = row["subscription_id"]
    mid = row["message_id"]
    tid = row["thread_id"]
    return AlertDeliveryLogEntry(
        id=int(row["id"]),
        owner_id=int(row["owner_id"]),
        subscription_id=int(sub_id) if sub_id is not None else None,
        dest_type=str(row["dest_type"] or ""),
        chat_id=int(row["chat_id"]),
        message_id=int(mid) if mid is not None else None,
        thread_id=int(tid) if tid is not None else None,
        twitch_username=str(row["twitch_username"] or ""),
        alert_type=str(row["alert_type"] or ""),
        sent_at=str(sent or ""),
        twitch_user_id=str(row["twitch_user_id"] or ""),
        stream_id=str(row["stream_id"] or ""),
    )


def _row_to_sub(row: Any) -> Subscription:
    keys = set(row.keys())
    image_file_id = None
    if "image_file_id" in keys and row["image_file_id"]:
        image_file_id = str(row["image_file_id"])
    image_position = ""
    if "image_position" in keys and row["image_position"]:
        image_position = str(row["image_position"])
    return Subscription(
        id=row["id"],
        owner_id=row["owner_id"],
        twitch_username=row["twitch_username"],
        twitch_user_id=row["twitch_user_id"],
        message_template=row["message_template"],
        dest_type=row["dest_type"],
        chat_id=row["chat_id"],
        thread_id=row["thread_id"],
        enabled=bool(row["enabled"]),
        delete_previous=bool(row["delete_previous"]),
        notify_delete_fail=bool(row["notify_delete_fail"]),
        disable_link_preview=bool(row["disable_link_preview"]),
        disable_notification=bool(row["disable_notification"])
        if "disable_notification" in keys
        else False,
        manual_template=bool(row["manual_template"])
        if "manual_template" in keys
        else False,
        manual_alert_text=str(row["manual_alert_text"] or "")
        if "manual_alert_text" in keys
        else "",
        manual_alert_stream_id=str(row["manual_alert_stream_id"] or "")
        if "manual_alert_stream_id" in keys
        else "",
        end_stream_stats=bool(row["end_stream_stats"])
        if "end_stream_stats" in keys
        else False,
        discord_webhook=str(row["discord_webhook"] or "")
        if "discord_webhook" in keys
        else "",
        webhook_url=str(row["webhook_url"] or "") if "webhook_url" in keys else "",
        webhook_secret=str(row["webhook_secret"] or "")
        if "webhook_secret" in keys
        else "",
        strip_name_mentions=bool(row["strip_name_mentions"])
        if "strip_name_mentions" in keys
        else False,
        attach_chat_button=bool(row["attach_chat_button"])
        if "attach_chat_button" in keys
        else False,
        attach_live_remind_button=bool(row["attach_live_remind_button"])
        if "attach_live_remind_button" in keys
        else False,
        custom_buttons=str(row["custom_buttons"] or "[]")
        if "custom_buttons" in keys
        else "[]",
        multistream_channels=str(row["multistream_channels"] or "[]")
        if "multistream_channels" in keys
        else "[]",
        button_style=str(row["button_style"] or "")
        if "button_style" in keys
        else "",
        delay_minutes=int(row["delay_minutes"] or 0),
        suppress_repeat_minutes=int(row["suppress_repeat_minutes"] or 0),
        repeat_notify_minutes=str(row["repeat_notify_minutes"] or "")
        if "repeat_notify_minutes" in keys
        else "",
        block_overlap=bool(row["block_overlap"])
        if "block_overlap" in keys
        else False,
        block_repeat_when_last=bool(row["block_repeat_when_last"])
        if "block_repeat_when_last" in keys
        else False,
        schedule_reminder_minutes=int(row["schedule_reminder_minutes"] or 0)
        if "schedule_reminder_minutes" in keys
        else 0,
        schedule_reminder_configured=bool(row["schedule_reminder_configured"])
        if "schedule_reminder_configured" in keys
        else False,
        notify_on_live=bool(row["notify_on_live"]) if "notify_on_live" in keys else True,
        notify_on_end=bool(row["notify_on_end"]) if "notify_on_end" in keys else False,
        notify_on_category_change=bool(row["notify_on_category_change"])
        if "notify_on_category_change" in keys
        else False,
        notify_on_collab=bool(row["notify_on_collab"])
        if "notify_on_collab" in keys
        else False,
        collab_message_template=str(row["collab_message_template"] or "")
        if "collab_message_template" in keys
        else "",
        collab_edit_previous=bool(row["collab_edit_previous"])
        if "collab_edit_previous" in keys
        else False,
        notify_on_drops=bool(row["notify_on_drops"]) if "notify_on_drops" in keys else False,
        drops_game_id=str(row["drops_game_id"] or "") if "drops_game_id" in keys else "",
        ignore_keywords=str(row["ignore_keywords"] or ""),
        use_global_ignore=bool(row["use_global_ignore"])
        if "use_global_ignore" in keys
        else False,
        category_filter=str(row["category_filter"] or "")
        if "category_filter" in keys
        else "",
        image_file_id=image_file_id,
        image_position=image_position if image_file_id else "",
        notify_cooldown_until=(
            row["notify_cooldown_until"].isoformat()
            if row["notify_cooldown_until"] is not None
            and not isinstance(row["notify_cooldown_until"], str)
            else row["notify_cooldown_until"]
        ),
        last_message_id=row["last_message_id"],
        last_companion_message_id=(
            int(row["last_companion_message_id"])
            if "last_companion_message_id" in keys
            and row["last_companion_message_id"] is not None
            else None
        ),
        pinned_message_id=(
            int(row["pinned_message_id"])
            if "pinned_message_id" in keys and row["pinned_message_id"] is not None
            else None
        ),
        last_schedule_reminder_segment_id=(
            str(row["last_schedule_reminder_segment_id"])
            if "last_schedule_reminder_segment_id" in keys
            and row["last_schedule_reminder_segment_id"]
            else None
        ),
        last_schedule_reminder_day=(
            str(row["last_schedule_reminder_day"])
            if "last_schedule_reminder_day" in keys
            and row["last_schedule_reminder_day"]
            else None
        ),
        schedule_reminder_block_repeats=bool(row["schedule_reminder_block_repeats"])
        if "schedule_reminder_block_repeats" in keys
        else False,
        from_twitch_sync=bool(row["from_twitch_sync"])
        if "from_twitch_sync" in keys
        else False,
        paused_for_reauth=bool(row["paused_for_reauth"])
        if "paused_for_reauth" in keys
        else False,
        from_watch_suggest=bool(row["from_watch_suggest"])
        if "from_watch_suggest" in keys
        else False,
        sync_user_edited=bool(row["sync_user_edited"])
        if "sync_user_edited" in keys
        else False,
        category_watch_prefs=str(row["category_watch_prefs"] or "")
        if "category_watch_prefs" in keys
        else "",
        category_watch_live_ids=str(row["category_watch_live_ids"] or "")
        if "category_watch_live_ids" in keys
        else "",
        category_watch_primed=bool(row["category_watch_primed"])
        if "category_watch_primed" in keys
        else False,
        release_watch_prefs=str(row["release_watch_prefs"] or "")
        if "release_watch_prefs" in keys
        else "",
        giveaway_watch_prefs=str(row["giveaway_watch_prefs"] or "")
        if "giveaway_watch_prefs" in keys
        else "",
        delete_other_alerts=bool(row["delete_other_alerts"])
        if "delete_other_alerts" in keys
        else False,
        pin_message=bool(row["pin_message"]) if "pin_message" in keys else False,
        top_donations=bool(row["top_donations"]) if "top_donations" in keys else False,
        top_donations_template=str(row["top_donations_template"] or "")
        if "top_donations_template" in keys
        else "",
        is_demo=bool(row["is_demo"]) if "is_demo" in keys else False,
        trial_paused=bool(row["trial_paused"]) if "trial_paused" in keys else False,
        delivery_paused=bool(row["delivery_paused"])
        if "delivery_paused" in keys
        else False,
        notify_on_schedule_cancel=bool(row["notify_on_schedule_cancel"])
        if "notify_on_schedule_cancel" in keys
        else False,
        schedule_cancel_template=str(row["schedule_cancel_template"] or "")
        if "schedule_cancel_template" in keys
        else "",
        schedule_cancel_notified_days=str(
            row["schedule_cancel_notified_days"] or "[]"
        )
        if "schedule_cancel_notified_days" in keys
        else "[]",
        use_stream_defaults=bool(row["use_stream_defaults"])
        if "use_stream_defaults" in keys
        else False,
        stream_platform=(
            str(row["stream_platform"] or "twitch").strip().lower() or "twitch"
            if "stream_platform" in keys
            else "twitch"
        ),
        stream_url=str(row["stream_url"] or "") if "stream_url" in keys else "",
        faceit_player_id=str(row["faceit_player_id"] or "")
        if "faceit_player_id" in keys
        else "",
        faceit_game=str(row["faceit_game"] or "") if "faceit_game" in keys else "",
        faceit_nickname=str(row["faceit_nickname"] or "")
        if "faceit_nickname" in keys
        else "",
        notify_faceit_match_ready=bool(row["notify_faceit_match_ready"])
        if "notify_faceit_match_ready" in keys
        else False,
        notify_faceit_match_finished=bool(row["notify_faceit_match_finished"])
        if "notify_faceit_match_finished" in keys
        else False,
        faceit_match_seen=str(row["faceit_match_seen"] or "")
        if "faceit_match_seen" in keys
        else "",
        created_at=str(row["created_at"] or "") if "created_at" in keys else "",
    )


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_on_notify_cooldown(sub: Subscription) -> bool:
    try:
        from premium import effective_suppress_repeat_minutes

        minutes = effective_suppress_repeat_minutes(sub)
    except Exception:
        minutes = max(0, int(sub.suppress_repeat_minutes or 0))
    if minutes <= 0:
        return False
    until = _parse_utc(sub.notify_cooldown_until)
    if until is None:
        return False
    return datetime.now(timezone.utc) < until
