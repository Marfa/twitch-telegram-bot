"""User-flow navigation: every wizard/submenu screen exposes Cancel, Back, or menu."""
from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

from db import open_database
from i18n import (
    SUPPORTED_LOCALES,
    t,
    admin_menu,
    admin_other_audience_keyboard,
    admin_type_keyboard,
    alert_type_keyboard,
    broadcast_menu,
    btn,
    delete_all_confirm_keyboard,
    ignore_igdb_delete_keyboard,
    ignore_igdb_pick_keyboard,
    ignore_keywords_keyboard,
    ignored_words_keyboard,
    main_menu,
    new_sub_other_keyboard,
    other_menu,
    partner_menu,
    premium_cancel_reason_keyboard,
    premium_cancel_reason_other_keyboard,
    premium_early_keyboard,
    premium_gate_keyboard,
    premium_gift_keyboard,
    premium_promo_keyboard,
    premium_refund_confirm_keyboard,
    premium_refund_list_keyboard,
    settings_menu,
    bot_settings_menu,
    auth_tokens_menu,
    language_keyboard,
    stream_schedule_confirm_keyboard,
    stream_schedule_duration_keyboard,
    stream_schedule_mode_keyboard,
    stream_schedule_vacation_active_keyboard,
    stream_schedule_vacation_auto_keyboard,
    stored_typo_fix_keyboard,
    manual_template_confirm_keyboard,
    template_link_check_keyboard,
    template_typo_keyboard,
    subscriptions_menu,
    watch_cats_nav_keyboard,
    watch_delivery_keyboard,
    watch_filters_keyboard,
    watch_lang_keyboard,
    watch_mature_keyboard,
    watch_tags_keyboard,
    watch_viewers_keyboard,
    wizard_menu,
)
from self_check.flow_nav import (
    markup_has_escape_hatch,
    markups_from_call,
    turn_has_escape_hatch,
)

_FREE_UID = 900001
_ADMIN_UID = 1


def _assert_no_submenu_sticky(
    markups: list, *, lang: str = "ru", user_id: int = _FREE_UID
) -> None:
    """Inline panels may pulse main_menu; submenu reply keyboards stay forbidden."""
    from bot_helpers import _menu

    expected = {b.text for row in _menu(lang, user_id).keyboard for b in row}
    for m in markups:
        kb = getattr(m, "keyboard", None)
        if not kb:
            continue
        got = {b.text for row in kb for b in row}
        assert got == expected, (
            f"submenu sticky reply keyboard not allowed: {sorted(got - expected)}"
        )


class _BotCapture:
    def __init__(self) -> None:
        self.markups: list = []
        self.texts: list[str] = []
        self.pulsed_wizard = False

    @staticmethod
    def _text_from_call(args, kwargs) -> str | None:
        if "text" in kwargs and kwargs["text"] is not None:
            return str(kwargs["text"])
        if args and len(args) >= 2 and args[1] is not None:
            return str(args[1])
        return None

    def wrap(self, bot: AsyncMock) -> AsyncMock:
        async def _send_message(*args, **kwargs):
            text = self._text_from_call(args, kwargs)
            if text is not None:
                self.texts.append(text)
            self.markups.extend(markups_from_call(kwargs))
            return SimpleNamespace(message_id=len(self.markups) + 1, chat_id=0)

        async def _delete_message(*args, **kwargs):
            return None

        bot.send_message = AsyncMock(side_effect=_send_message)
        bot.delete_message = AsyncMock(side_effect=_delete_message)
        return bot

    def wrap_message(self, msg: MagicMock) -> MagicMock:
        async def _reply_text(*args, **kwargs):
            text = self._text_from_call(args, kwargs)
            if text is not None:
                self.texts.append(text)
            self.markups.extend(markups_from_call(kwargs))
            return SimpleNamespace(message_id=len(self.markups) + 1, chat_id=0)

        msg.reply_text = AsyncMock(side_effect=_reply_text)
        return msg

    def wrap_query(self, query: AsyncMock) -> AsyncMock:
        async def _edit_message_text(*args, **kwargs):
            text = self._text_from_call(args, kwargs)
            if text is not None:
                self.texts.append(text)
            self.markups.extend(markups_from_call(kwargs))
            return None

        async def _edit_message_reply_markup(*args, **kwargs):
            self.markups.extend(markups_from_call(kwargs))
            return None

        query.edit_message_text = AsyncMock(side_effect=_edit_message_text)
        query.edit_message_reply_markup = AsyncMock(
            side_effect=_edit_message_reply_markup
        )
        return query

    def note_pulse(self) -> None:
        self.pulsed_wizard = True

    def assert_turn(self, step: str) -> None:
        assert turn_has_escape_hatch(
            self.markups, pulsed_wizard_keyboard=self.pulsed_wizard
        ), (
            f"{step}: expected Cancel, Back, or menu keyboard; "
            f"got markups={self.markups!r}, pulsed_wizard={self.pulsed_wizard}"
        )
        self.markups.clear()
        self.texts.clear()
        self.pulsed_wizard = False


def _sanitize_twitch(tw):
    # Auto-child MagicMocks are truthy; receive_channel treats any truthy
    # parse_team_name as a Twitch Team URL. Skip real TwitchClient methods.
    parse = getattr(tw, "parse_team_name", None)
    if isinstance(parse, MagicMock) and parse.side_effect is None and isinstance(
        parse.return_value, MagicMock
    ):
        parse.return_value = None
    return tw


def _app(db, twitch=None):
    bot = AsyncMock()
    bot.id = 42
    bot.get_chat = AsyncMock()
    bot.set_chat_menu_button = AsyncMock()
    application = MagicMock()
    application.bot = bot
    application.bot_data = {
        "db": db,
        "twitch": _sanitize_twitch(twitch or MagicMock()),
        "pending_schedule_publishes": {},
    }
    return application, bot


def _ctx(application, user_data=None):
    ctx = MagicMock()
    ctx.application = application
    ctx.bot = application.bot
    ctx.user_data = user_data if user_data is not None else {}
    ctx.chat_data = {}
    return ctx


def _msg_update(user_id: int, text: str = "hi", capture: _BotCapture | None = None):
    update = MagicMock()
    update.callback_query = None
    update.effective_user = SimpleNamespace(id=user_id, is_bot=False)
    update.effective_chat = SimpleNamespace(id=user_id)
    msg = MagicMock()
    msg.text = text
    msg.chat_id = user_id
    if capture is not None:
        capture.wrap_message(msg)
    else:
        msg.reply_text = AsyncMock()
    update.effective_message = msg
    return update


def _cb_update(user_id: int, data: str, capture: _BotCapture | None = None):
    query = AsyncMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user = SimpleNamespace(id=user_id)
    msg = MagicMock()
    msg.chat_id = user_id
    msg.message_id = 1
    if capture is not None:
        capture.wrap_query(query)
        capture.wrap_message(msg)
    else:
        query.edit_message_text = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        msg.reply_text = AsyncMock()
    query.message = msg
    update = MagicMock()
    update.callback_query = query
    update.effective_user = SimpleNamespace(id=user_id, is_bot=False)
    update.effective_message = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    update.effective_message.text = ""
    update.effective_chat = SimpleNamespace(id=user_id)
    return update, query


def _btn_vis_len(text: str) -> int:
    """Rough display width: emoji / symbol blocks ≈ 2 columns."""
    text = text.replace("\ufe0f", "")
    n = 0
    for ch in text:
        o = ord(ch)
        if o == 0x200D:
            continue
        if o >= 0x1F300 or 0x2600 <= o <= 0x27BF or 0x1F1E6 <= o <= 0x1F1FF:
            n += 2
        else:
            n += 1
    return n


# Soft budgets for ~360px Telegram mobile (single-line ellipsis).
_BTN_FIT_BUDGET = {1: 28, 2: 16, 3: 10}


def _check_menu_button_sticky_aliases() -> None:
    """Sticky Android keeps old reply labels after rename — aliases must still match.

    Critical prod regression (2026-12): shortened main-menu btn_* left Android
    clients sending pre-rename text; handlers only matched the new labels.
    """
    import inspect

    from bot_helpers import _btn_filter
    from i18n import (
        _MENU_BUTTON_LEGACY,
        is_menu_button,
        menu_button_texts,
    )

    assert _MENU_BUTTON_LEGACY, "expected sticky rename aliases in _MENU_BUTTON_LEGACY"
    src = inspect.getsource(_btn_filter)
    assert "menu_button_texts" in src, (
        "_btn_filter must match via menu_button_texts (current + legacy)"
    )

    # Main-row renames that shipped dead Android taps until aliases landed.
    required_legacy = {
        "new": ("➕ Новая подписка", "➕ New subscription"),
        "import_twitch": ("⬇️ Импорт подписок", "⬇️ Import subscriptions"),
        "list": ("📋 Мои подписки", "📋 My subscriptions"),
        "alert_history": ("📜 История оповещений", "📜 Alert history"),
    }
    for key, must in required_legacy.items():
        texts = menu_button_texts(key)
        for label in must:
            assert label in texts, f"{key}: missing required legacy {label!r}"

    for key, legacy in _MENU_BUTTON_LEGACY.items():
        filt = _btn_filter(key)
        pattern = filt.pattern
        for label in legacy:
            assert label in menu_button_texts(key), (
                f"{key}: legacy {label!r} not in menu_button_texts"
            )
            assert is_menu_button(label), f"is_menu_button missed legacy {label!r}"
            assert pattern.fullmatch(label), (
                f"_btn_filter({key!r}) misses legacy {label!r}"
            )
        for loc in SUPPORTED_LOCALES:
            cur = btn(key, loc)
            assert cur in menu_button_texts(key)
            if key == "beta_mode":
                assert pattern.fullmatch(cur) or pattern.fullmatch(f"{cur} (1/2)"), (
                    f"_btn_filter({key!r}) misses current {cur!r}"
                )
            else:
                assert pattern.fullmatch(cur), (
                    f"_btn_filter({key!r}) misses current {cur!r}"
                )


def _check_menu_button_label_fit() -> None:
    """Paired menu rows must keep labels within mobile half-width budgets."""
    from i18n import (
        bot_settings_menu_inline,
        other_menu_inline,
        settings_menu_inline,
        subscriptions_menu_inline,
        welcome_start_keyboard,
    )

    builders = (
        ("main_menu", lambda loc: main_menu(loc)),
        ("other_menu", lambda loc: other_menu(loc)),
        ("other_menu_inline", lambda loc: other_menu_inline(loc)),
        (
            "settings_menu",
            lambda loc: settings_menu(loc, beta_enrolled=0, beta_total=0),
        ),
        (
            "settings_menu_inline",
            lambda loc: settings_menu_inline(loc, beta_enrolled=0, beta_total=0),
        ),
        ("bot_settings_menu", lambda loc: bot_settings_menu(loc)),
        ("bot_settings_menu_inline", lambda loc: bot_settings_menu_inline(loc)),
        (
            "subscriptions_menu_inline",
            lambda loc: subscriptions_menu_inline(
                loc, delete=True, cart=True, pause_notifications=True
            ),
        ),
        ("new_sub_other_keyboard", lambda loc: new_sub_other_keyboard(loc)),
        ("welcome_start_keyboard", lambda loc: welcome_start_keyboard(loc)),
    )
    for loc in SUPPORTED_LOCALES:
        for name, build in builders:
            markup = build(loc)
            rows = getattr(markup, "inline_keyboard", None) or getattr(
                markup, "keyboard", None
            )
            assert rows, f"{name} ({loc}) empty keyboard"
            for i, row in enumerate(rows):
                cols = len(row)
                budget = _BTN_FIT_BUDGET.get(cols, 7)
                for b in row:
                    label = getattr(b, "text", None) or ""
                    vl = _btn_vis_len(label)
                    assert vl <= budget, (
                        f"{name} ({loc}) row {i} cols={cols}: "
                        f"{label!r} vis={vl} > budget {budget}"
                    )


def _check_submenu_reply_keyboards() -> None:
    from i18n import (
        admin_menu_inline,
        auth_tokens_menu_inline,
        bot_settings_menu_inline,
        broadcast_menu_inline,
        other_menu_inline,
        partner_menu_inline,
        settings_menu_inline,
    )

    from i18n import subscriptions_menu_inline, wizard_nav_inline

    for loc in SUPPORTED_LOCALES:
        cases = [
            ("subscriptions_menu", subscriptions_menu(loc)),
            ("other_menu", other_menu(loc)),
            ("settings_menu", settings_menu(loc, beta_enrolled=0, beta_total=0)),
            ("bot_settings_menu", bot_settings_menu(loc)),
            ("auth_tokens_menu", auth_tokens_menu(loc)),
            ("partner_menu", partner_menu(loc)),
            ("broadcast_menu", broadcast_menu(loc)),
            ("admin_menu", admin_menu(loc)),
            ("wizard_menu", wizard_menu(loc)),
            ("wizard_menu_no_back", wizard_menu(loc, back=False)),
            ("wizard_nav_inline", wizard_nav_inline(loc)),
            ("wizard_nav_inline_no_back", wizard_nav_inline(loc, back=False)),
            (
                "subscriptions_menu_inline",
                subscriptions_menu_inline(
                    loc, delete=True, cart=True, pause_notifications=True
                ),
            ),
            ("other_menu_inline", other_menu_inline(loc)),
            (
                "settings_menu_inline",
                settings_menu_inline(loc, beta_enrolled=0, beta_total=0),
            ),
            ("admin_menu_inline", admin_menu_inline(loc)),
            (
                "admin_menu_inline_demo",
                admin_menu_inline(loc, demo_active=True),
            ),
            ("bot_settings_menu_inline", bot_settings_menu_inline(loc)),
            ("auth_tokens_menu_inline", auth_tokens_menu_inline(loc)),
            ("partner_menu_inline", partner_menu_inline(loc)),
            ("broadcast_menu_inline", broadcast_menu_inline(loc)),
        ]
        for name, markup in cases:
            assert markup_has_escape_hatch(markup), (
                f"{name} ({loc}) missing Cancel/Back/menu"
            )
        assert markup_has_escape_hatch(main_menu(loc)), (
            f"main_menu ({loc}) missing menu buttons"
        )


def _check_inline_wizard_keyboards() -> None:
    from handlers.giveaways import giveaways_hub_keyboard
    from handlers.when_stream import schedule_detail_keyboard
    from handlers.wizard import _twitch_link_offer_keyboard
    from i18n import (
        broadcast_feedback_keyboard,
        dm_main_menu_keyboard,
        drops_catalog_keyboard,
        image_position_keyboard,
        topics_intro_keyboard,
    )

    for loc in SUPPORTED_LOCALES:
        cases = [
            ("schedule_query_detail", schedule_detail_keyboard("week", loc)),
            ("broadcast_feedback", broadcast_feedback_keyboard(1, 0, 0, loc)),
            ("dm_main_menu", dm_main_menu_keyboard(loc)),
            ("topics_intro", topics_intro_keyboard(loc)),
            ("alert_type_keyboard", alert_type_keyboard(loc, show_drops=True)),
            (
                "alert_type_keyboard_giveaways",
                alert_type_keyboard(
                    loc, show_drops=True, show_release=True, show_giveaways=True
                ),
            ),
            (
                "giveaways_hub",
                giveaways_hub_keyboard(
                    loc, digest_enabled=True, show_fresh=True
                ),
            ),
            ("new_sub_other_keyboard", new_sub_other_keyboard(loc)),
            ("premium_gate_first", premium_gate_keyboard(loc, first_step=True)),
            ("premium_gate_later", premium_gate_keyboard(loc, first_step=False)),
            (
                "premium_gate_buy_feat",
                premium_gate_keyboard(
                    loc,
                    first_step=True,
                    buy_feature_id="alert_types",
                    buy_stars=20,
                ),
            ),
            (
                "premium_cancel_reason",
                premium_cancel_reason_keyboard(loc, kind="stars", target=""),
            ),
            (
                "premium_cancel_reason_other",
                premium_cancel_reason_other_keyboard(
                    loc, kind="stars", target=""
                ),
            ),
            (
                "premium_refund_list",
                premium_refund_list_keyboard(
                    loc, [(42, "Feature — 20 ⭐")]
                ),
            ),
            (
                "premium_refund_confirm",
                premium_refund_confirm_keyboard(loc, 42),
            ),
            ("premium_early_soft", premium_early_keyboard(loc)),
            ("premium_promo", premium_promo_keyboard(loc)),
            ("stream_schedule_confirm", stream_schedule_confirm_keyboard(loc)),
            ("stream_schedule_mode", stream_schedule_mode_keyboard(loc)),
            ("stream_schedule_vacation_auto", stream_schedule_vacation_auto_keyboard(loc)),
            ("stream_schedule_vacation_active", stream_schedule_vacation_active_keyboard(loc)),
            ("stream_schedule_duration", stream_schedule_duration_keyboard(loc)),
            ("admin_type", admin_type_keyboard(loc)),
            ("admin_audience", admin_other_audience_keyboard(loc)),
            ("ignored_words", ignored_words_keyboard(loc, has_words=False)),
            ("ignored_words_clear", ignored_words_keyboard(loc, has_words=True)),
            (
                "ignored_words_igdb",
                ignored_words_keyboard(
                    loc, has_words=False, has_igdb=True, show_igdb=True
                ),
            ),
            (
                "ignore_igdb_pick",
                ignore_igdb_pick_keyboard(
                    loc,
                    [
                        {"kind": "genre", "id": 1, "name": "Shooter"},
                        {"kind": "publisher", "id": 2, "name": "Valve"},
                    ],
                ),
            ),
            (
                "ignore_igdb_delete",
                ignore_igdb_delete_keyboard(
                    loc,
                    [{"kind": "genre", "id": 1, "name": "Shooter"}],
                    {0},
                ),
            ),
            (
                "ignore_keywords_wizard",
                ignore_keywords_keyboard(
                    loc,
                    show_back=True,
                    show_cancel=True,
                    show_igdb=True,
                    has_igdb=True,
                ),
            ),
            (
                "ignore_keywords_edit",
                ignore_keywords_keyboard(
                    loc,
                    as_cancel=True,
                    has_words=True,
                    show_igdb=True,
                    has_igdb=False,
                ),
            ),
            ("language_settings", language_keyboard(loc)),
            ("delete_all_confirm", delete_all_confirm_keyboard(loc)),
            ("template_typo", template_typo_keyboard(loc)),
            ("template_link_check", template_link_check_keyboard(loc)),
            ("manual_template_confirm", manual_template_confirm_keyboard(loc)),
            ("stored_typo_fix", stored_typo_fix_keyboard(loc)),
            ("watch_cats_nav", watch_cats_nav_keyboard(loc, has_cats=False)),
            ("watch_filters", watch_filters_keyboard(
                loc,
                want_tags=False,
                want_viewers=False,
                want_language=False,
                want_mature=False,
            )),
            ("watch_viewers", watch_viewers_keyboard(loc)),
            ("watch_lang", watch_lang_keyboard(loc)),
            ("watch_mature", watch_mature_keyboard(loc)),
            ("watch_tags", watch_tags_keyboard(loc)),
            ("watch_delivery", watch_delivery_keyboard(loc)),
            ("image_position", image_position_keyboard(loc)),
            (
                "image_position_after_only",
                image_position_keyboard(loc, allow_before=False),
            ),
            ("watch_delivery_suggest", watch_delivery_keyboard(loc, show_nav=False)),
            ("twitch_link_offer", _twitch_link_offer_keyboard(loc, "shroud")),
            ("premium_gift_plans", premium_gift_keyboard(loc, user_id=_FREE_UID)),
            (
                "drops_catalog",
                drops_catalog_keyboard(
                    loc,
                    [{"name": "Camp", "game_name": "Game", "id": "1"}],
                ),
            ),
        ]
        for name, markup in cases:
            assert markup_has_escape_hatch(markup), (
                f"{name} ({loc}) missing inline Cancel/Back/decline"
            )


async def _scenario_menus_and_wizards(db) -> None:
    from handlers.settings import open_other_menu, open_settings_menu
    from handlers.stream_schedule import start_stream_schedule
    from handlers.watch import start_watch_lucky

    cap = _BotCapture()

    application, bot = _app(db)
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    ctx = _ctx(application)
    await open_other_menu(update, ctx)
    cap.assert_turn("open_other_menu")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("watch", "ru"), cap)
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    with (
        patch("handlers.watch.analytics.capture"),
        patch(
            "handlers.watch._fetch_lucky_watch_suggestions",
            new=AsyncMock(return_value=([], [], [])),
        ),
    ):
        await start_watch_lucky(update, ctx)
    cap.assert_turn("watch_lucky_other")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    cap.assert_turn("open_settings_menu")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("new", "ru"), cap)
    ctx = _ctx(application)
    from handlers.wizard import _go_alert_type_prompt

    await _go_alert_type_prompt(update, ctx, "ru")
    cap.assert_turn("wizard_alert_type")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    with patch("handlers.stream_schedule.beta_features.is_enabled", return_value=False):
        await start_stream_schedule(update, ctx)
    cap.assert_turn("stream_schedule_confirm")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    with patch("handlers.stream_schedule.beta_features.is_enabled", return_value=True):
        await start_stream_schedule(update, ctx)
    cap.assert_turn("stream_schedule_mode")

    async def _pulse(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.stream_schedule.beta_features.is_enabled", return_value=True
    ), patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse):
        from handlers.stream_schedule import stream_schedule_mode_callback

        await start_stream_schedule(update, ctx)
        cap.assert_turn("stream_schedule_mode")
        update, _query = _cb_update(_FREE_UID, "stream_sched:mode:week", cap)
        cap.wrap(bot)
        await stream_schedule_mode_callback(update, ctx)
        cap.assert_turn("stream_schedule_after_mode")


async def _scenario_wizard_channel_step(db) -> None:
    from handlers.wizard import _go_channel_prompt

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application, {"alert_type": "live"})
    await _go_channel_prompt(update, ctx, "ru")
    cap.assert_turn("wizard_channel")


async def _scenario_wizard_external_channel(db) -> None:
    """§2 go-live link for Kick/YouTube/… → external live wizard."""
    from handlers.wizard import _wz, receive_channel
    from i18n import t as tr

    twitch = MagicMock()
    twitch.parse_username.return_value = None
    twitch.is_twitch_url.return_value = False

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "https://kick.com/xqc", cap)
    ctx = _ctx(application, {"alert_type": "live"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]
    assert ctx.user_data.get("external_stream") is True
    assert ctx.user_data.get("stream_platform") == "kick"
    assert ctx.user_data.get("twitch_user_id") == "ext:kick:xqc"
    assert "kick.com/xqc" in str(ctx.user_data.get("stream_url") or "")
    cap.assert_turn("wizard_external_channel")

    # Non-live alert type rejects external URLs (stays on CHANNEL).
    application, bot = _app(db, twitch=twitch)
    update = _msg_update(_FREE_UID, "https://kick.com/xqc")
    ctx = _ctx(application, {"alert_type": "end"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["CHANNEL"]
    live_only = tr("channel_external_live_only", "ru")
    assert any(
        live_only in str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.await_args_list
    )


def _inline_callbacks(cap: _BotCapture) -> list[str]:
    return [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]


def _inline_labels(cap: _BotCapture) -> list[str]:
    return [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]


async def _scenario_wizard_external_extras_and_cover(db) -> None:
    """§2 external Extras and cover: supported options on, Twitch-only off."""
    from handlers.wizard import (
        _go_advanced_options_prompt,
        _go_image_ask_prompt,
        receive_advanced_options_section,
        receive_image_ask,
        _wz,
    )
    from twitch import STREAM_PREVIEW_IMAGE_ID, is_stream_preview_image

    def _external_ctx(application, platform: str):
        ctx = _ctx(application)
        ctx.user_data.update(
            {
                "alert_type": "live",
                "external_stream": True,
                "stream_platform": platform,
                "twitch_username": platform,
                "twitch_user_id": f"ext:{platform}:demo",
                "message_template": "{username} {url}",
            }
        )
        return ctx

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _external_ctx(application, "kick")
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    main_cbs = _inline_callbacks(cap)
    assert "advopt:toggle:strip" in main_cbs
    assert "advopt:toggle:preview" in main_cbs
    assert "advopt:toggle:image" in main_cbs
    assert "advopt:toggle:chat" not in main_cbs
    assert "advopt:toggle:apply_defaults" not in main_cbs
    cap.assert_turn("wizard_external_extras")

    update, _query = _cb_update(_FREE_UID, "advopt:section:advanced", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await receive_advanced_options_section(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    adv_cbs = _inline_callbacks(cap)
    assert "advopt:toggle:ignore" in adv_cbs
    assert "advopt:toggle:silent" in adv_cbs
    assert "advopt:toggle:streamer_topic" in adv_cbs
    assert "advopt:toggle:categories" not in adv_cbs
    assert "advopt:toggle:multistream" not in adv_cbs
    assert "advopt:toggle:collab" not in adv_cbs

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _external_ctx(application, "kick")
    state = await _go_image_ask_prompt(update, ctx, "ru")
    assert state == _wz()["IMAGE_ASK"]
    labels = _inline_labels(cap)
    assert any("Превью стрима" in lab for lab in labels), labels
    assert any("Использовать обложку" in lab for lab in labels), labels
    assert any("ИИ изображение" in lab for lab in labels), labels
    assert not any("Gif" in lab or "GIF" in lab or "Видео" in lab for lab in labels), labels
    cap.assert_turn("wizard_external_kick_cover")

    update, _query = _cb_update(_FREE_UID, "image_ask:stream_preview", cap)
    cap.wrap(bot)
    state = await receive_image_ask(update, ctx)
    assert state == _wz()["IMAGE_ASK"]
    assert is_stream_preview_image(ctx.user_data.get("image_file_id"))
    assert ctx.user_data.get("image_file_id") == STREAM_PREVIEW_IMAGE_ID

    update, _query = _cb_update(_FREE_UID, "image_ask:stream_video_preview", cap)
    cap.wrap(bot)
    state = await receive_image_ask(update, ctx)
    assert state == _wz()["IMAGE_ASK"]
    assert is_stream_preview_image(ctx.user_data.get("image_file_id"))

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _external_ctx(application, "youtube")
    state = await _go_image_ask_prompt(update, ctx, "ru")
    assert state == _wz()["IMAGE_ASK"]
    labels = _inline_labels(cap)
    assert any("Превью стрима" in lab for lab in labels), labels
    assert not any("Использовать обложку" in lab for lab in labels), labels
    assert not any("ИИ изображение" in lab for lab in labels), labels
    cap.assert_turn("wizard_external_youtube_cover")

    update, _query = _cb_update(_FREE_UID, "image_ask:game_cover", cap)
    cap.wrap(bot)
    state = await receive_image_ask(update, ctx)
    assert state == _wz()["IMAGE_ASK"]
    assert not ctx.user_data.get("image_file_id")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _external_ctx(application, "tiktok")
    state = await _go_image_ask_prompt(update, ctx, "ru")
    assert state == _wz()["IMAGE_ASK"]
    labels = _inline_labels(cap)
    assert any("сво" in lab.lower() for lab in labels), labels
    assert not any("Превью стрима" in lab for lab in labels), labels
    assert not any("Использовать обложку" in lab for lab in labels), labels
    cap.assert_turn("wizard_external_tiktok_cover")


async def _scenario_wizard_image_position(db) -> None:
    """§2.6 cover position: Before/After/Back, and Before hidden over the caption limit."""
    from handlers.wizard import (
        _image_position_prompt,
        _wz,
        receive_image_position,
        receive_image_upload,
        wizard_back,
    )

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)

    def _photo_update():
        update = _msg_update(_FREE_UID, "", cap)
        update.effective_message.photo = [SimpleNamespace(file_id="cover-file")]
        update.effective_message.animation = None
        update.effective_message.document = None
        return update

    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "alert_type": "live",
            "message_template": "Эфир {username}",
            "image_file_id": "",
        }
    )
    state = await receive_image_upload(_photo_update(), ctx)
    assert state == _wz()["IMAGE_POSITION"]
    cbs = _inline_callbacks(cap)
    assert "image_pos:before" in cbs
    assert "image_pos:after" in cbs
    assert "wizard_nav:back" in cbs
    cap.assert_turn("wizard_image_position")

    update, _query = _cb_update(_FREE_UID, "wizard_nav:back", cap)
    update.effective_message = update.callback_query.message
    cap.wrap(bot)
    state = await wizard_back(update, ctx)
    assert state == _wz()["IMAGE_UPLOAD"]
    cap.assert_turn("wizard_image_position_back")

    ctx.user_data["message_template"] = "я" * 1100
    state = await receive_image_upload(_photo_update(), ctx)
    assert state == _wz()["IMAGE_POSITION"]
    cbs = _inline_callbacks(cap)
    assert "image_pos:before" not in cbs
    assert "image_pos:after" in cbs
    assert "wizard_nav:back" in cbs
    assert "1100" in _image_position_prompt(ctx, "ru")
    cap.assert_turn("wizard_image_position_long")

    update, _query = _cb_update(_FREE_UID, "image_pos:before", cap)
    cap.wrap(bot)
    state = await receive_image_position(update, ctx)
    assert state == _wz()["IMAGE_POSITION"]
    assert ctx.user_data.get("image_position") in ("", None)
    cap.assert_turn("wizard_image_position_reject_before")


async def _scenario_wizard_team_channel(db) -> None:
    """§2 Twitch Team URL → team subscription wizard (live / reject upcoming)."""
    from handlers.wizard import _wz, receive_channel
    from i18n import t as tr

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    twitch = MagicMock()
    twitch.parse_team_name.side_effect = lambda text: (
        "livecoders"
        if "team/" in str(text or "").lower()
        else None
    )
    twitch.parse_username.return_value = None
    twitch.is_twitch_url.return_value = True
    twitch.team_page_url.side_effect = (
        lambda name: f"https://www.twitch.tv/team/{name}"
    )
    twitch.team_subscription_user_id.side_effect = lambda tid: f"team:{tid}"
    twitch.get_team.return_value = {
        "id": "6358",
        "team_name": "livecoders",
        "team_display_name": "Live Coders",
        "users": [{"user_id": "1", "user_login": "a", "user_name": "A"}],
    }

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "https://www.twitch.tv/team/livecoders", cap)
    ctx = _ctx(application, {"alert_type": "live"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]
    assert ctx.user_data.get("stream_platform") == "twitch_team"
    assert ctx.user_data.get("twitch_username") == "livecoders"
    assert ctx.user_data.get("twitch_user_id") == "team:6358"
    assert "team/livecoders" in str(ctx.user_data.get("stream_url") or "")
    cap.assert_turn("wizard_team_channel")

    # Upcoming is not supported for teams (stays on CHANNEL).
    application, bot = _app(db, twitch=twitch)
    update = _msg_update(_FREE_UID, "https://www.twitch.tv/team/livecoders")
    ctx = _ctx(application, {"alert_type": "upcoming"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["CHANNEL"]
    no_upcoming = tr("channel_team_no_upcoming", "ru")
    assert any(
        no_upcoming in str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.await_args_list
    )


async def _scenario_wizard_channel_dup_by_type(db) -> None:
    """§2 CHANNEL_DUP only when same streamer and same alert type."""
    from handlers.wizard import _wz, receive_channel
    from i18n import t as tr

    uid = _FREE_UID + 42
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    sub_id = db.add_subscription(
        owner_id=uid,
        twitch_username="duptype",
        twitch_user_id="9042",
        message_template="{username} live",
        dest_type="dm",
        chat_id=uid,
        thread_id=None,
        notify_on_live=True,
        notify_on_end=False,
    )

    twitch = MagicMock()
    twitch.parse_username.return_value = "duptype"
    twitch.get_user.return_value = {
        "id": "9042",
        "login": "duptype",
        "display_name": "DupType",
    }
    twitch.is_twitch_url.return_value = False

    # Different type → template step, no dup prompt.
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(uid, "duptype", cap)
    ctx = _ctx(application, {"alert_type": "end"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]
    dup_prompt = tr("channel_dup_prompt", "ru")
    assert not any(
        dup_prompt in str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.await_args_list
    )
    cap.assert_turn("wizard_channel_diff_type_no_dup")

    # Same type → CHANNEL_DUP with edit / continue.
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(uid, "duptype", cap)
    ctx = _ctx(application, {"alert_type": "live"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["CHANNEL_DUP"]
    reply_calls = update.effective_message.reply_text.await_args_list
    assert any(
        dup_prompt in str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in reply_calls
    )
    markup = next(
        (c.kwargs.get("reply_markup") for c in reply_calls if c.kwargs.get("reply_markup")),
        None,
    )
    assert markup is not None
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert f"dup:edit:{sub_id}" in cbs
    assert "dup:continue" in cbs


def _seed_live_sub(db, owner_id: int) -> int:
    return db.add_subscription(
        owner_id=owner_id,
        twitch_username="streamer",
        twitch_user_id="100",
        message_template="live {streamer}",
        dest_type="dm",
        chat_id=owner_id,
        thread_id=None,
    )


async def _scenario_subscriptions(db) -> None:
    """§4 Мои подписки — list, no-share without beta, delete confirm No, cart, pause."""
    from handlers.subscriptions import (
        edit_menu,
        list_subscriptions,
        on_list_delete,
        on_list_delete_confirm,
        open_cart_menu,
        open_subscriptions_menu,
        start_pause_notifications,
    )

    sub_id = _seed_live_sub(db, _FREE_UID)

    application, bot = _app(db)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("manage", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.beta_features.is_enabled", return_value=False
    ):
        await open_subscriptions_menu(update, ctx)
    cap.assert_turn("subscriptions_list")

    application, bot = _app(db)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("list", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions._deleted_subscriptions_cart_enabled",
        return_value=True,
    ), patch(
        "handlers.subscriptions._pause_notifications_enabled",
        return_value=True,
    ), patch(
        "handlers.subscriptions._share_enabled",
        return_value=False,
    ):
        await list_subscriptions(update, ctx)
    inline_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "menu_subs:delete" in inline_cbs
    assert "menu_subs:cart" in inline_cbs
    assert "menu_subs:pause" in inline_cbs
    assert any(cb.startswith("toggle:") for cb in inline_cbs)
    assert any(cb.startswith("edit:") for cb in inline_cbs)
    assert any(cb.startswith("list_del:") for cb in inline_cbs)
    assert not any(cb.startswith("share_show:") for cb in inline_cbs)
    cap.assert_turn("subscriptions_list_no_share")

    update, _query = _cb_update(_FREE_UID, f"list_del:{sub_id}", cap)
    ctx = _ctx(application, dict(ctx.user_data))
    await on_list_delete(update, ctx)
    cap.assert_turn("subscriptions_list_delete_confirm")

    update, query = _cb_update(_FREE_UID, f"list_del_no:{sub_id}", cap)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    with patch(
        "handlers.subscriptions.beta_features.is_enabled", return_value=False
    ):
        await on_list_delete_confirm(update, ctx)
    query.edit_message_text.assert_awaited()
    restored_cbs = [
        (b.callback_data or "")
        for row in (query.edit_message_text.call_args.kwargs.get("reply_markup")
                    or SimpleNamespace(inline_keyboard=[])).inline_keyboard
        for b in row
    ]
    assert any(cb.startswith("list_del:") for cb in restored_cbs)

    # Cart shows the same detail cards as «Мои подписки» (type, settings, dest).
    cart_sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="cartchan",
        twitch_user_id="101",
        message_template="cart {streamer}",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        delay_minutes=15,
        attach_chat_button=True,
        enabled=True,
    )
    assert db.delete_subscription(cart_sub_id, _FREE_UID, to_cart=True)

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("cart", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions._deleted_subscriptions_cart_enabled",
        return_value=True,
    ), patch(
        "handlers.subscriptions.prem.deleted_subscriptions_cart_days",
        return_value=10,
    ):
        await open_cart_menu(update, ctx)
    cart_blob = "\n".join(cap.texts)
    assert "cartchan" in cart_blob
    assert "• Оповещение: начало стрима" in cart_blob
    assert "• Кнопка чата: да" not in cart_blob
    cart_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any(cb.startswith("delete_cart_sel:") for cb in cart_cbs)
    assert "delete_cart_restore_go" in cart_cbs
    cap.assert_turn("subscriptions_cart_details")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("pause_notifications", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions._pause_notifications_enabled", return_value=True
    ):
        state = await start_pause_notifications(update, ctx)
    assert state is not None
    pause_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "wizard_nav:cancel" in pause_cbs
    cap.assert_turn("subscriptions_pause")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    cap.assert_turn("subscriptions_edit")
    assert sub_id > 0


async def _scenario_settings_and_partner(db) -> None:
    from handlers.partner import open_partner_menu
    from handlers.settings import open_auth_tokens_menu, start_ignored_words

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("auth_tokens", "ru"), cap)
    ctx = _ctx(application)
    await open_auth_tokens_menu(update, ctx)
    labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert btn("auth_tokens_revoke_twitch", "ru") in labels
    assert btn("auth_tokens_revoke_donationalerts", "ru") in labels
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("settings_auth_tokens")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("partner", "ru"), cap)
    ctx = _ctx(application)
    await open_partner_menu(update, ctx)
    assert any(getattr(m, "inline_keyboard", None) for m in cap.markups)
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("partner_menu")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("ignored_words", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.settings.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        await start_ignored_words(update, ctx)
    cap.assert_turn("settings_ignored_words")


async def _scenario_ignore_igdb(db) -> None:
    """§8 — IGDB ignore genres prompt + delete categories (beta)."""
    from handlers.settings import start_ignore_igdb, start_ignore_igdb_delete
    from twitch import IGNORE_IGDB_BETA_ID

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    db.set_beta_enrollment(_FREE_UID, IGNORE_IGDB_BETA_ID, True)
    db.set_global_ignore_igdb(
        _FREE_UID, [{"kind": "genre", "id": 12, "name": "RPG"}]
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "ignored_words:igdb", cap)
    ctx = _ctx(application)
    await start_ignore_igdb(update, ctx)
    cap.assert_turn("settings_ignore_igdb_prompt")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "ignored_words:igdb_del", cap)
    ctx = _ctx(application)
    await start_ignore_igdb_delete(update, ctx)
    cap.assert_turn("settings_ignore_igdb_delete")


async def _scenario_admin_command(db) -> None:
    """§11 — /admin opens the Admin panel for ADMIN_USER_IDS only."""
    from bot import open_admin_menu

    db.upsert_user(_ADMIN_UID)
    db.set_user_locale(_ADMIN_UID, "ru")
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_ADMIN_UID, "/admin", cap)
    ctx = _ctx(application)
    with patch("bot._is_admin", return_value=True), patch(
        "bot.demo_mode.is_active", return_value=False
    ):
        await open_admin_menu(update, ctx)
    assert any(t("menu_admin", "ru") in text for text in cap.texts), cap.texts
    assert any(
        (b.callback_data or "").startswith("menu_admin:")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ), cap.markups
    cap.assert_turn("admin_cmd_menu")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "/admin", cap)
    ctx = _ctx(application)
    with patch("bot._is_admin", return_value=False):
        await open_admin_menu(update, ctx)
    assert not cap.texts, cap.texts
    assert not any(
        getattr(m, "inline_keyboard", None) for m in cap.markups
    ), cap.markups


async def _scenario_admin_broadcast(db) -> None:
    from bot import open_admin_menu
    from handlers.broadcast import admin_broadcast_start, admin_select_type

    db.upsert_user(_ADMIN_UID)
    db.set_user_locale(_ADMIN_UID, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_ADMIN_UID, btn("admin", "ru"), cap)
    ctx = _ctx(application)
    with patch("bot._is_admin", return_value=True), patch(
        "bot.demo_mode.is_active", return_value=False
    ):
        await open_admin_menu(update, ctx)
    cap.assert_turn("admin_menu")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_ADMIN_UID, btn("broadcast_new", "ru"), cap)
    ctx = _ctx(application)
    with patch("handlers.broadcast._can_use_admin_tools", return_value=True):
        await admin_broadcast_start(update, ctx)
    # Type picker includes Max channel post (no audience step) — on the keyboard.
    type_btn_texts: list[str] = []
    for markup in cap.markups:
        for row in getattr(markup, "inline_keyboard", None) or []:
            for button in row:
                label = getattr(button, "text", None)
                if label:
                    type_btn_texts.append(str(label))
    assert t("broadcast_type_max", "ru") in type_btn_texts
    cap.assert_turn("admin_broadcast_type")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_ADMIN_UID, "admin_type:bot_update", cap)
    ctx = _ctx(application)
    with patch("handlers.broadcast._is_admin", return_value=True):
        await admin_select_type(update, ctx)
    cap.assert_turn("admin_broadcast_text")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_ADMIN_UID, "admin_type:other", cap)
    ctx = _ctx(application, {"admin_msg_type": "other"})
    with patch("handlers.broadcast._is_admin", return_value=True):
        await admin_select_type(update, ctx)
    cap.assert_turn("admin_broadcast_audience")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_ADMIN_UID, "admin_type:max", cap)
    ctx = _ctx(application)
    with patch("handlers.broadcast._is_admin", return_value=True):
        state = await admin_select_type(update, ctx)
    from bot import ADMIN_MSG_TEXT

    assert state == ADMIN_MSG_TEXT
    cap.assert_turn("admin_broadcast_max_text")
    assert ctx.user_data.get("admin_msg_type") == "max"
    assert ctx.user_data.get("admin_pin_message") is False

    from handlers.broadcast import admin_receive_text, admin_schedule_callback
    from bot import ADMIN_MSG_SCHEDULE
    from i18n import schedule_keyboard

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_ADMIN_UID, "Max channel post", cap)
    update.effective_message.text_html = None
    ctx = _ctx(application, {"admin_msg_type": "max", "admin_pin_message": False})
    with patch("handlers.broadcast._is_admin", return_value=True):
        state = await admin_receive_text(update, ctx)
    assert state == ADMIN_MSG_SCHEDULE
    # Schedule screen has no Cancel/Back (same as other sched:* flows); check pin only.
    assert any(
        str(getattr(b, "callback_data", "") or "") == "sched:pin"
        and ("⬜️" in str(getattr(b, "text", "") or "")
             or "✅" in str(getattr(b, "text", "") or ""))
        for m in cap.markups
        for r in (getattr(m, "inline_keyboard", None) or [])
        for b in r
    ), "Max schedule must expose pin checkbox"

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_ADMIN_UID, "sched:pin", cap)
    ctx = _ctx(
        application,
        {
            "admin_msg_type": "max",
            "admin_pin_message": False,
            "admin_msg_text": "hi",
            "schedule": {"date_page": 0, "date_offset": 0},
        },
    )
    with patch("handlers.broadcast._is_admin", return_value=True):
        state = await admin_schedule_callback(update, ctx)
    assert state == ADMIN_MSG_SCHEDULE
    assert ctx.user_data.get("admin_pin_message") is True
    kb = schedule_keyboard(
        "ru",
        {"date_page": 0, "date_offset": 0},
        show_pin=True,
        pin_message=True,
    )
    assert any(
        (getattr(b, "callback_data", None) == "sched:pin"
         and str(getattr(b, "text", "")).startswith("✅"))
        for r in kb.inline_keyboard
        for b in r
    )


async def _scenario_admin_subscription_lookup(db) -> None:
    """Admin «Подписка»: prompt Cancel; first 5 + «Загрузить ещё»; miss keeps retry armed."""
    from telegram.ext import ApplicationHandlerStop

    from handlers.admin_subscription_lookup import (
        admin_cancel_subscription_lookup,
        admin_more_subscription_lookup,
        admin_start_subscription_lookup,
        handle_admin_subscription_lookup,
    )

    db.upsert_user(_ADMIN_UID)
    db.set_user_locale(_ADMIN_UID, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_ADMIN_UID, btn("subscription", "ru"), cap)
    with patch(
        "handlers.admin_subscription_lookup._can_use_admin_tools", return_value=True
    ):
        await admin_start_subscription_lookup(update, ctx)
    assert ctx.user_data.get("admin_sub_lookup") is True
    prompt = t("admin_sub_prompt", "ru")
    assert any(prompt in text for text in cap.texts), cap.texts
    assert any(
        c.kwargs.get("disable_web_page_preview") is True
        for c in bot.send_message.await_args_list
    ), bot.send_message.await_args_list
    cap.assert_turn("admin_sub_prompt")

    async def _get_chat(chat_id, *args, **kwargs):
        if isinstance(chat_id, str) and chat_id.lstrip("@").isalpha():
            raise RuntimeError("username not found")
        cid = int(chat_id)
        return SimpleNamespace(
            id=cid,
            username="",
            first_name="Lookup",
            last_name="Target",
            full_name="Lookup Target",
        )

    bot.get_chat = AsyncMock(side_effect=_get_chat)

    # Unknown @username → not found, but keep the lookup flag for a retry.
    update = _msg_update(_ADMIN_UID, "@nouserlookupxyz", cap)
    update.effective_message.forward_origin = None
    with patch(
        "handlers.admin_subscription_lookup._can_use_admin_tools", return_value=True
    ):
        try:
            await handle_admin_subscription_lookup(update, ctx)
            raise AssertionError("expected ApplicationHandlerStop after not found")
        except ApplicationHandlerStop:
            pass
    assert ctx.user_data.get("admin_sub_lookup") is True
    not_found = t("admin_sub_not_found", "ru")
    miss_calls = update.effective_message.reply_text.await_args_list
    assert any(
        (c.args and not_found in str(c.args[0]))
        or not_found in str(c.kwargs.get("text") or "")
        for c in miss_calls
    ), miss_calls
    assert any(
        c.kwargs.get("disable_web_page_preview") is True for c in miss_calls
    ), miss_calls
    cap.assert_turn("admin_sub_not_found")

    # Follow-up numeric ID: first five + «Загрузить ещё», then the sixth.
    target_uid = 424242424
    db.upsert_user(target_uid)
    for i in range(6):
        db.add_subscription(
            owner_id=target_uid,
            twitch_username=f"streamer{i}",
            twitch_user_id=str(1000 + i),
            message_template=f"live {i}",
            dest_type="dm",
            chat_id=target_uid,
            thread_id=None,
        )
    sends_before = len(bot.send_message.await_args_list)
    update = _msg_update(_ADMIN_UID, str(target_uid), cap)
    update.effective_message.forward_origin = None
    with patch(
        "handlers.admin_subscription_lookup._can_use_admin_tools", return_value=True
    ):
        try:
            await handle_admin_subscription_lookup(update, ctx)
            raise AssertionError("expected ApplicationHandlerStop after hit")
        except ApplicationHandlerStop:
            pass
    assert "admin_sub_lookup" not in ctx.user_data
    page1_calls = bot.send_message.await_args_list[sends_before:]
    page1_texts = [
        str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in page1_calls
    ]
    joined1 = "\n".join(page1_texts)
    assert any("Подписок: 6" in text for text in page1_texts), page1_texts
    assert "Подписка #1" in joined1 and "Подписка #5" in joined1, page1_texts
    assert "Подписка #6" not in joined1, page1_texts
    more_cbs = [
        b.callback_data
        for c in page1_calls
        for row in (
            getattr(c.kwargs.get("reply_markup"), "inline_keyboard", None) or []
        )
        for b in row
        if getattr(b, "callback_data", None)
    ]
    assert f"admin_sub:more:{target_uid}:5" in more_cbs, more_cbs
    assert any(
        getattr(b, "text", None) == btn("admin_sub_more", "ru")
        for c in page1_calls
        for row in (
            getattr(c.kwargs.get("reply_markup"), "inline_keyboard", None) or []
        )
        for b in row
    ), page1_calls
    # Result dump «Загрузить ещё» is not an escape hatch; skip assert_turn.
    cap.markups.clear()
    cap.texts.clear()

    sends_before = len(bot.send_message.await_args_list)
    update, query = _cb_update(
        _ADMIN_UID, f"admin_sub:more:{target_uid}:5", cap
    )
    with patch(
        "handlers.admin_subscription_lookup._can_use_admin_tools", return_value=True
    ):
        await admin_more_subscription_lookup(update, ctx)
    query.edit_message_reply_markup.assert_awaited()
    page2_calls = bot.send_message.await_args_list[sends_before:]
    page2_texts = [
        str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in page2_calls
    ]
    joined2 = "\n".join(page2_texts)
    assert "Подписка #6" in joined2, page2_texts
    assert not any(
        getattr(c.kwargs.get("reply_markup"), "inline_keyboard", None)
        for c in page2_calls
    ), page2_calls
    cap.markups.clear()
    cap.texts.clear()

    # Cancel clears the armed flag after a miss.
    ctx.user_data["admin_sub_lookup"] = True
    update, _query = _cb_update(_ADMIN_UID, "admin_sub:cancel", cap)
    await admin_cancel_subscription_lookup(update, ctx)
    assert "admin_sub_lookup" not in ctx.user_data


async def _scenario_knockads_review(db) -> None:
    """§12 — new KnockAds creative: admin preview with Approve/Reject and menu."""
    from knockads import _notify_admins_creative, on_knockads_review

    db.upsert_user(_ADMIN_UID)
    db.set_user_locale(_ADMIN_UID, "ru")
    creative = db.ensure_knockads_creative(
        "h:flow-nav",
        '{"text_html":"<b>Hi</b>","button_text":"Open","click_url":"https://app.knockads.com/c/x"}',
    )
    ad = {
        "text_html": "<b>Hi</b>",
        "button_text": "Open",
        "click_url": "https://app.knockads.com/c/x",
    }

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    with patch("config.ADMIN_USER_IDS", [_ADMIN_UID]):
        await _notify_admins_creative(
            bot, db, creative_id=int(creative["id"]), ad=ad
        )
    assert any(t("knockads_review_intro", "ru") in text for text in cap.texts), cap.texts
    callbacks = [
        str(getattr(button, "callback_data", "") or "")
        for markup in cap.markups
        for row in (getattr(markup, "inline_keyboard", None) or [])
        for button in row
    ]
    assert f"ka:ok:{int(creative['id'])}" in callbacks, callbacks
    assert f"ka:no:{int(creative['id'])}" in callbacks, callbacks
    cap.assert_turn("knockads_review")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_ADMIN_UID, f"ka:ok:{int(creative['id'])}", cap)
    ctx = _ctx(application)
    with patch("bot_helpers._can_use_admin_tools", return_value=True):
        await on_knockads_review(update, ctx)
    query.answer.assert_awaited()
    cap.assert_turn("knockads_review_approved")
    stored = db.get_knockads_creative(int(creative["id"]))
    assert stored is not None and stored["status"] == "approved"


async def _scenario_dm_main_menu(db) -> None:
    """§12 admin/status DM: «Вернуться в главное меню» restores Reply menu."""
    from handlers.broadcast import on_dm_main_menu

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "dm_menu", cap)
    ctx = _ctx(application)
    await on_dm_main_menu(update, ctx)
    cap.assert_turn("system_dm_main_menu")


async def _scenario_feedback(db) -> None:
    from bot import report_problem

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("feedback", "ru"), cap)
    ctx = _ctx(application)
    await report_problem(update, ctx)
    cap.assert_turn("feedback")


async def _scenario_wizard_deep(db) -> None:
    from handlers.wizard import (
        _go_alert_type_prompt,
        _go_link_preview_prompt,
        _go_template_prompt,
        _prompt_dest_step,
        receive_alert_type,
        receive_channel,
        receive_dest_type,
    )

    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("new", "ru"), cap)
    ctx = _ctx(application)
    from handlers.wizard import _go_alert_type_prompt

    await _go_alert_type_prompt(update, ctx, "ru")
    update, _query = _cb_update(_FREE_UID, "alert_type:live", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    cap.wrap(bot)
    await receive_dest_type(update, ctx)
    update = _msg_update(_FREE_UID, "streamer", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_channel(update, ctx)
    update = _msg_update(_FREE_UID, "tpl", cap)
    cap.wrap(bot)
    await _go_template_prompt(update, ctx, "ru")
    update = _msg_update(_FREE_UID, "x", cap)
    cap.wrap(bot)
    ctx.user_data.setdefault("alert_type", "live")
    await _prompt_dest_step(update, ctx, "ru", edit=False)
    update = _msg_update(_FREE_UID, "x", cap)
    cap.wrap(bot)
    await _go_link_preview_prompt(update, ctx, "ru")
    cap.assert_turn("wizard_deep_dest_link_preview")


async def _scenario_steam_library_import(db) -> None:
    """§6.4 Steam import (releases) — ID prompt + mode keyboards expose Cancel."""
    from bot import STEAM_LIB_ID
    from handlers.steam_library import (
        _cancel_kb,
        _mode_kb,
        cancel_steam_import,
        start_steam_import_release,
    )
    from telegram.ext import ConversationHandler

    assert markup_has_escape_hatch(_cancel_kb("ru"))
    assert markup_has_escape_hatch(_mode_kb("ru"))
    mode_cbs = [
        b.callback_data
        for row in _mode_kb("ru").inline_keyboard
        for b in row
    ]
    assert "steam:mode:once" in mode_cbs
    assert "steam:mode:sync" in mode_cbs
    assert "steam:cancel" in mode_cbs

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "rel:steam", cap)
    update.effective_message = query.message
    with patch("handlers.steam_library.gaugedb.api_configured", return_value=True), patch(
        "handlers.steam_library.analytics.capture"
    ):
        state = await start_steam_import_release(update, _ctx(application))
    assert state == STEAM_LIB_ID
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "steam:cancel"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    assert any("SteamID64" in (txt or "") for txt in cap.texts)
    assert any(
        "купленных" in (txt or "") or "purchased" in (txt or "").lower()
        for txt in cap.texts
    )
    cap.assert_turn("steam_import_release_prompt")

    update, query = _cb_update(_FREE_UID, "steam:cancel")
    state = await cancel_steam_import(update, _ctx(application))
    assert state == ConversationHandler.END
    query.answer.assert_awaited()
    query.edit_message_text.assert_awaited()


async def _scenario_subscriptions_list_steam_sync(db) -> None:
    """§4 / §6.4 — My subscriptions → Releases shows Steam sync checkbox."""
    from db.models import (
        ReleasePlatformPref,
        ReleaseWatchPrefs,
        dump_release_watch_prefs,
    )
    from handlers.subscriptions import (
        _deliver_subs_list,
        on_list_steam_sync_toggle,
    )
    from i18n import t

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    for sub in list(db.get_subscriptions_by_owner(_FREE_UID)):
        db.delete_subscription(sub.id, _FREE_UID, to_cart=False)

    prefs = ReleaseWatchPrefs(
        igdb_game_id=101,
        game_name="Sync Game",
        days_before=1,
        platforms=[ReleasePlatformPref(6, "PC", 2_000_000_000, "2030")],
        date_unknown=False,
    )
    db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="Sync Game",
        twitch_user_id=f"rel:{_FREE_UID}:sync",
        message_template="release",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        notify_on_live=False,
        release_watch_prefs=dump_release_watch_prefs(prefs),
    )
    db.upsert_steam_sync(
        _FREE_UID,
        "76561197960287930",
        period_days=7,
        next_sync_at="2026-01-01T00:00:00+00:00",
        last_sync_at="2026-01-01T00:00:00+00:00",
        sync_giveaways=False,
        sync_releases=True,
    )

    application, bot = _app(db)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_FREE_UID, btn("list", "ru"), cap)
    release_subs = [
        s
        for s in db.get_subscriptions_by_owner(_FREE_UID)
        if (getattr(s, "release_watch_prefs", "") or "").strip()
    ]
    with patch(
        "handlers.subscriptions.beta_features.is_enabled", return_value=False
    ), patch(
        "handlers.subscriptions.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await _deliver_subs_list(
            bot=bot,
            db=db,
            owner_id=_FREE_UID,
            lang="ru",
            subs=release_subs,
            reply_message=update.effective_message,
            context=ctx,
        )
    cbs = {
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    }
    assert "list_steam_sync:toggle" in cbs
    labels = [
        b.text or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any(t("steam_sync_list_toggle", "ru") in lab for lab in labels)
    assert any(lab.startswith("✅") for lab in labels)
    # Steam sync sits immediately above «Delete several».
    for m in cap.markups:
        kb = getattr(m, "inline_keyboard", None) or []
        flat = [b.callback_data or "" for row in kb for b in row]
        if "list_steam_sync:toggle" in flat and "menu_subs:delete" in flat:
            assert flat.index("list_steam_sync:toggle") < flat.index("menu_subs:delete")
            break
    else:
        raise AssertionError("steam sync / delete order not found on keyboard")
    cap.assert_turn("subscriptions_list_steam_sync_on")

    update, query = _cb_update(_FREE_UID, "list_steam_sync:toggle", cap)
    with patch(
        "handlers.subscriptions.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch("handlers.background_jobs.sync_optional_jobs"):
        state = await on_list_steam_sync_toggle(update, ctx)
    from telegram.ext import ConversationHandler

    assert state == ConversationHandler.END
    row = db.get_steam_sync(_FREE_UID)
    assert row is not None and row.sync_releases is False
    query.edit_message_reply_markup.assert_awaited()
    cap.assert_turn("subscriptions_list_steam_sync_off")

    # Re-enable asks for SteamID first (same prompt as import), then days later.
    from bot import STEAM_LIB_ID

    update, query = _cb_update(_FREE_UID, "list_steam_sync:toggle", cap)
    with patch(
        "handlers.subscriptions.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch("handlers.steam_library.gaugedb.api_configured", return_value=True):
        state = await on_list_steam_sync_toggle(update, ctx)
    assert state == STEAM_LIB_ID
    row = db.get_steam_sync(_FREE_UID)
    assert row is not None and row.sync_releases is False
    assert any(t("steam_import_prompt", "ru") in (m or "") for m in cap.texts)
    assert any("76561197960287930" in (m or "") for m in cap.texts)
    assert not any(
        t("steam_import_sync_days_prompt", "ru") in (m or "") for m in cap.texts
    )
    cap.assert_turn("subscriptions_list_steam_sync_enable_ask_id")


async def _scenario_import(db) -> None:
    from handlers.subscriptions import on_import_oauth_manual, start_twitch_import

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("import_twitch", "ru"), cap)
    ctx = _ctx(application)
    with patch("config.twitch_oauth_redirect_uri", return_value=""):
        await start_twitch_import(update, ctx)
    cap.assert_turn("import_oauth_unavailable")

    twitch = MagicMock()
    twitch.build_authorize_url.return_value = "https://id.twitch.tv/oauth2/authorize?x=1"
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("import_twitch", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "config.twitch_oauth_redirect_uri",
        return_value="https://example.com/oauth/callback",
    ), patch("health.create_pending_login_state", return_value="oauth-state"):
        await start_twitch_import(update, ctx)
    cap.assert_turn("import_oauth_success")

    # Saved OAuth → manual import + Cancel (no authorize URL).
    db.upsert_user(_FREE_UID)
    db.upsert_twitch_sync(
        owner_id=_FREE_UID,
        twitch_user_id="tw1",
        refresh_token="rtok",
        period_days=7,
        next_sync_at="2099-01-01T00:00:00+00:00",
    )
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("import_twitch", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "config.twitch_oauth_redirect_uri",
        return_value="https://example.com/oauth/callback",
    ):
        await start_twitch_import(update, ctx)
    found_manual = any(
        getattr(key, "callback_data", None) == "import_oauth:manual"
        for markup in cap.markups
        for row in (getattr(markup, "inline_keyboard", None) or [])
        for key in row
    )
    assert found_manual, "expected import_oauth:manual when refresh token is saved"
    cap.assert_turn("import_oauth_manual")

    twitch.refresh_user_token.return_value = {
        "access_token": "at",
        "refresh_token": "rtok2",
    }
    twitch.get_followed_channels.return_value = [
        {"broadcaster_id": "99", "broadcaster_login": "impchan"}
    ]
    application, bot = _app(db, twitch=twitch)
    query = AsyncMock()
    query.data = "import_oauth:manual"
    query.from_user = SimpleNamespace(id=_FREE_UID)
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=_FREE_UID),
        effective_message=None,
    )
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions._deliver_import_result", new=AsyncMock()
    ) as deliver:
        await on_import_oauth_manual(update, ctx)
    query.answer.assert_awaited()
    deliver.assert_awaited()
    subs = [
        s
        for s in db.get_subscriptions_by_owner(_FREE_UID)
        if (s.twitch_username or "").lower() == "impchan"
    ]
    assert len(subs) == 1
    assert subs[0].enabled is False


async def _scenario_alert_history(db) -> None:
    from handlers.alert_history import on_alert_history_page, show_alert_history

    for i in range(55):
        db.add_alert_history(
            _FREE_UID,
            subscription_id=None,
            twitch_username=f"ch{i}",
            alert_type="live",
            message_text="history line " + ("x" * 72),
        )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("alert_history", "ru"), cap)
    ctx = _ctx(application)
    with patch("handlers.alert_history.prem.has_feature", new=AsyncMock(return_value=False)):
        await show_alert_history(update, ctx)
    cap.assert_turn("alert_history_page0")
    pages = ctx.user_data.get("alert_history_pages") or []
    if len(pages) > 1:
        update, _query = _cb_update(_FREE_UID, "alert_history:page:1", cap)
        cap.wrap(bot)
        await on_alert_history_page(update, ctx)
        cap.assert_turn("alert_history_page1")


async def _scenario_group_schedule_picker(db) -> None:
    """§1 group /week|/day|/when: multi-streamer picker → detail with Back."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from handlers.when_stream import (
        on_schedule_query_callback,
        week_schedule_command,
    )
    from telegram.constants import ChatType

    now = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
    slot = {
        "id": "s1",
        "start_time": "2030-01-02T15:00:00Z",
        "category": {"name": "Fallout"},
    }
    db_mock = MagicMock()
    db_mock.get_user_locale = MagicMock(return_value="ru")
    db_mock.get_enabled_subscriptions_by_chat_id = MagicMock(
        return_value=[
            SimpleNamespace(twitch_user_id="1", twitch_username="alpha"),
            SimpleNamespace(twitch_user_id="2", twitch_username="beta"),
        ]
    )
    twitch = MagicMock()
    twitch.get_channel_schedule = MagicMock(
        return_value={"segments": [slot], "vacation": None}
    )

    cap = _BotCapture()
    msg = MagicMock()
    cap.wrap_message(msg)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=_FREE_UID),
        effective_chat=SimpleNamespace(id=-1003, type=ChatType.SUPERGROUP),
        effective_message=msg,
        callback_query=None,
    )
    ctx = MagicMock()
    ctx.bot = AsyncMock()
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    ctx.bot.delete_message = AsyncMock()
    ctx.application.bot_data = {"db": db_mock, "twitch": twitch}
    msg.chat = SimpleNamespace(type=ChatType.SUPERGROUP, id=-1003)

    with patch("handlers.when_stream.reply_lang", return_value="ru"):
        with patch("handlers.when_stream.datetime") as mock_dt:
            mock_dt.now = MagicMock(return_value=now)
            mock_dt.combine = datetime.combine
            await week_schedule_command(update, ctx)
        assert msg.reply_text.await_args.args[0] == t("schedule_found_streamers", "ru")
        picker = msg.reply_text.await_args.kwargs.get("reply_markup")
        assert picker is not None
        assert any(
            (btn.callback_data or "").startswith("schq:week:")
            for row in picker.inline_keyboard
            for btn in row
        )

        query = AsyncMock()
        query.data = "schq:week:1"
        query.message = SimpleNamespace(chat_id=-1003)
        query.answer = AsyncMock()
        cap.wrap_query(query)
        cb_update = SimpleNamespace(
            effective_user=SimpleNamespace(id=_FREE_UID),
            effective_chat=SimpleNamespace(id=-1003, type=ChatType.SUPERGROUP),
            effective_message=None,
            callback_query=query,
        )
        with patch("handlers.when_stream.datetime") as mock_dt:
            mock_dt.now = MagicMock(return_value=now)
            mock_dt.combine = datetime.combine
            await on_schedule_query_callback(cb_update, ctx)
        detail_text = query.edit_message_text.await_args.args[0]
        assert 'href="https://www.twitch.tv/alpha"' in detail_text
        assert "Fallout" in detail_text
        detail_kb = query.edit_message_text.await_args.kwargs.get("reply_markup")
        assert markup_has_escape_hatch(detail_kb), "schedule detail missing « Назад"
        assert query.edit_message_text.await_args.kwargs.get("parse_mode")

        query.edit_message_text.reset_mock()
        query.data = "schq:list:week"
        with patch("handlers.when_stream.datetime") as mock_dt:
            mock_dt.now = MagicMock(return_value=now)
            mock_dt.combine = datetime.combine
            await on_schedule_query_callback(cb_update, ctx)
        assert query.edit_message_text.await_args.args[0] == t(
            "schedule_found_streamers", "ru"
        )


async def _scenario_schedule_publish_chain(db) -> None:
    from datetime import date

    from handlers.stream_schedule import (
        _finish_stream_schedule,
        stream_schedule_duration_callback,
        stream_schedule_publish_callback,
        stream_schedule_tz,
    )

    async def _pulse(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    schedule_ctx = {
        "stream_schedule_entries": [
            {"date": date(2026, 8, 27), "time": "18:00", "game": "Just Chatting"}
        ],
    }

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application, dict(schedule_ctx))
    with patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse):
        await _finish_stream_schedule(update, ctx, "ru")
    cap.assert_turn("stream_schedule_publish")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application, dict(schedule_ctx))
    update, _query = _cb_update(_FREE_UID, "stream_sched:publish:1", cap)
    cap.wrap(bot)
    with patch(
        "handlers.stream_schedule.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse):
        await stream_schedule_publish_callback(update, ctx)
    cap.assert_turn("stream_schedule_tz")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application, {**schedule_ctx, "stream_schedule_tz_resume": "duration"})
    update = _msg_update(_FREE_UID, "+3", cap)
    cap.wrap(bot)
    with patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse):
        await stream_schedule_tz(update, ctx)
    cap.assert_turn("stream_schedule_duration")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application, dict(schedule_ctx))
    db.set_schedule_utc_offset_minutes(_FREE_UID, 180)
    update, _query = _cb_update(_FREE_UID, "stream_sched:duration:2", cap)
    cap.wrap(bot)
    with patch("config.twitch_oauth_redirect_uri", return_value=""):
        await stream_schedule_duration_callback(update, ctx)
    cap.assert_turn("stream_schedule_publish_auth_unavailable")


async def _scenario_schedule_deferred_week(db) -> None:
    """§5 Week publish for non-Partner/Affiliate — deferred notice keeps menu."""
    from datetime import date

    from handlers.stream_schedule import (
        _complete_schedule_publish,
        _finish_stream_schedule,
        _pending_schedule_publishes,
        stream_schedule_publish_callback,
    )
    from telegram.ext import ConversationHandler

    async def _pulse(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    async def _pulse_reply(bot, chat_id, reply_markup):
        cap.note_pulse()

    # Publish prompt: inline No is escape; also pulse main menu after dismiss path.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [
                {"date": date(2099, 1, 5), "time": "18:00", "game": "Just Chatting"}
            ],
            "stream_schedule_clear_mode": "all",
        },
    )
    update = _msg_update(_FREE_UID, "x", cap)
    with patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse), patch(
        "handlers.stream_schedule._pulse_reply_keyboard", new=_pulse_reply
    ):
        await _finish_stream_schedule(update, ctx, "ru")
    cap.assert_turn("stream_schedule_publish")

    # Decline publish → lasting cancelled + main menu (no ✓ stub).
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [
                {"date": date(2099, 1, 5), "time": "18:00", "game": "Just Chatting"}
            ],
        },
    )
    update, query = _cb_update(_FREE_UID, "stream_sched:publish:0", cap)
    cap.wrap(bot)
    state = await stream_schedule_publish_callback(update, ctx)
    assert state == ConversationHandler.END
    query.edit_message_text.assert_not_awaited()
    bot.delete_message.assert_awaited()
    cap.assert_turn("stream_schedule_publish_cancel")

    # Deferred Helix publish message carries main menu.
    application, bot = _app(db)
    application.job_queue = None
    cap = _BotCapture()
    cap.wrap(bot)
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    twitch = application.bot_data["twitch"]
    twitch.get_token_user = MagicMock(return_value={"broadcaster_type": ""})
    _pending_schedule_publishes(application)[_FREE_UID] = {
        "entries": [{"date": "2099-01-05", "time": "19:00", "game": "Game"}],
        "updates": [],
        "deletes": [],
        "duration": 120,
        "clear_mode": "all",
        "utc_offset_minutes": 180,
    }
    with patch("oauth_tokens.apply_oauth_success_tokens", return_value=True), patch(
        "oauth_tokens.restore_after_twitch_oauth", new_callable=AsyncMock
    ):
        await _complete_schedule_publish(
            application,
            _FREE_UID,
            None,
            {
                "access_token": "access",
                "refresh_token": "refresh-token",
                "twitch_user_id": "tw123",
            },
        )
    assert db.has_any_deferred_schedule_publish()
    texts = [
        c.args[1] if len(c.args) > 1 else c.kwargs.get("text")
        for c in bot.send_message.await_args_list
    ]
    assert any("понедельник" in str(t) for t in texts)
    cap.assert_turn("stream_schedule_publish_deferred")
    db.clear_deferred_schedule_publish(_FREE_UID)


async def _wizard_to_template_step(cap: _BotCapture, application, ctx, user_id: int = _FREE_UID):
    from handlers.wizard import receive_alert_type, receive_channel

    twitch = application.bot_data["twitch"]
    update, _query = _cb_update(user_id, "alert_type:live", cap)
    cap.wrap(application.bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    update = _msg_update(user_id, "streamer", cap)
    cap.wrap(application.bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_channel(update, ctx)


async def _scenario_wizard_manual_template_confirm(db) -> None:
    """§2.4 manual template: confirm screen, Back clears the checkbox, Next continues."""
    from handlers.wizard import _wz, receive_manual_template_toggle

    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await _wizard_to_template_step(cap, application, ctx)
    cap.markups.clear()
    cap.texts.clear()

    update, query = _cb_update(_FREE_UID, "manual_tpl:toggle", cap)
    update.effective_message = query.message
    cap.wrap(bot)
    state = await receive_manual_template_toggle(update, ctx)
    assert state == _wz()["MANUAL_TEMPLATE_CONFIRM"], state
    assert ctx.user_data.get("manual_template") is True
    confirm = t("manual_template_confirm", "ru")
    assert any(confirm in text for text in cap.texts), cap.texts
    cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "manual_tpl:back" in cbs, cbs
    assert "manual_tpl:go" in cbs, cbs
    cap.assert_turn("wizard_manual_template_confirm")

    update, query = _cb_update(_FREE_UID, "manual_tpl:back", cap)
    update.effective_message = query.message
    cap.wrap(bot)
    state = await receive_manual_template_toggle(update, ctx)
    assert state == _wz()["TEMPLATE"], state
    assert ctx.user_data.get("manual_template") is False
    assert _markup_has_callback(cap.markups, "manual_tpl:toggle")
    assert not _markup_has_callback(cap.markups, "manual_tpl:next")
    cap.assert_turn("wizard_manual_template_back")

    update, query = _cb_update(_FREE_UID, "manual_tpl:toggle", cap)
    update.effective_message = query.message
    cap.wrap(bot)
    state = await receive_manual_template_toggle(update, ctx)
    assert state == _wz()["MANUAL_TEMPLATE_CONFIRM"], state
    cap.markups.clear()
    cap.texts.clear()

    update, query = _cb_update(_FREE_UID, "manual_tpl:go", cap)
    update.effective_message = query.message
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        state = await receive_manual_template_toggle(update, ctx)
    from telegram.ext import ConversationHandler

    # Post-template step is now the create-wizard draft editor screen.
    assert state == ConversationHandler.END, state
    assert ctx.user_data.get("manual_template") is True
    drafts = [
        s
        for s in db.get_subscriptions_by_owner(_FREE_UID)
        if getattr(s, "wizard_draft", False)
    ]
    assert drafts, "expected a wizard draft subscription"
    draft = max(drafts, key=lambda s: int(s.id))
    assert draft.manual_template is True
    assert draft.enabled is False
    assert _markup_has_callback(cap.markups, f"wzfinish:{draft.id}")


async def _scenario_wizard_end_stream_stats(db) -> None:
    """§2.4 stream-end template: stats checkbox under manual template, Cancel/Back stay."""
    from end_stream_stats import end_stream_stats_block
    from handlers.wizard import (
        _wz,
        receive_alert_type,
        receive_channel,
        receive_dest_type,
        receive_end_stream_stats_toggle,
        receive_template,
    )

    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)

    update, _query = _cb_update(_FREE_UID, "alert_type:end", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    cap.wrap(bot)
    await receive_dest_type(update, ctx)
    update = _msg_update(_FREE_UID, "streamer", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"], state
    assert "end_stats:toggle" in _inline_callbacks(cap), _inline_callbacks(cap)
    assert "manual_tpl:toggle" in _inline_callbacks(cap)
    assert any(t("end_stream_stats_hint", "ru") in text for text in cap.texts), cap.texts
    cap.assert_turn("wizard_end_stream_stats_prompt")

    cap.markups.clear()
    cap.texts.clear()
    update, query = _cb_update(_FREE_UID, "end_stats:toggle", cap)
    update.effective_message = query.message
    cap.wrap(bot)
    state = await receive_end_stream_stats_toggle(update, ctx)
    assert state == _wz()["TEMPLATE"], state
    assert ctx.user_data.get("end_stream_stats") is True
    labels = _inline_labels(cap)
    assert any(t("end_stream_stats_label", "ru") in label and label.startswith("✅") for label in labels), labels
    cap.assert_turn("wizard_end_stream_stats_on")

    update = _msg_update(_FREE_UID, "{username} закончил стрим", cap)
    cap.wrap(bot)
    state = await receive_template(update, ctx)
    assert state in (_wz()["TEMPLATE_LINK"], _wz()["ADVANCED_OPTIONS"]), state
    stored = str(ctx.user_data.get("message_template") or "")
    assert end_stream_stats_block("ru", "twitch") in stored, stored
    cap.assert_turn("wizard_end_stream_stats_template")


async def _scenario_wizard_template_typo(db) -> None:
    """§2 wizard — template typo prompt; Yes auto-fixes, No keeps original."""
    from handlers.wizard import (
        receive_image_ask,
        receive_template,
        receive_template_typo_confirm,
    )

    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await _wizard_to_template_step(cap, application, ctx)

    typo_template = "{username} в эфире!\n{name}\nКатегория: {game)"
    update = _msg_update(_FREE_UID, typo_template, cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=False)
    ), patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_template(update, ctx)
    assert ctx.user_data.get("pending_template") == typo_template
    assert "message_template" not in ctx.user_data
    cap.assert_turn("wizard_template_typo_prompt")

    fixed_template = "{username} в эфире!\n{name}\nКатегория: {game}"
    update, _query = _cb_update(_FREE_UID, "template_typo:1", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=False)
    ):
        await receive_template_typo_confirm(update, ctx)
    assert ctx.user_data.get("message_template") == fixed_template
    assert ctx.user_data.get("pending_template") is None
    bot.send_message.assert_awaited()
    fixed_calls = [
        c
        for c in bot.send_message.call_args_list
        if c.args and c.args[0] == _FREE_UID and "исправлен" in str(c.args[1]).lower()
    ]
    assert fixed_calls, "expected template_typo_fixed message after Yes"

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await _wizard_to_template_step(cap, application, ctx)
    update = _msg_update(_FREE_UID, typo_template, cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=False)
    ), patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_template(update, ctx)
    cap.assert_turn("wizard_template_typo_prompt_no")
    update, _query = _cb_update(_FREE_UID, "template_typo:0", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=False)
    ):
        await receive_template_typo_confirm(update, ctx)
    assert ctx.user_data.get("message_template") == typo_template
    from handlers.wizard import receive_advanced_options_next

    update, _query = _cb_update(_FREE_UID, "advopt:next", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        await receive_advanced_options_next(update, ctx)
    update, _query = _cb_update(_FREE_UID, "dest:dm", cap)
    cap.wrap(bot)

    async def _pulse(*_a, **_k):
        cap.note_pulse()

    with patch(
        "handlers.wizard.prem.can_enable_more_async", new=AsyncMock(return_value=True)
    ), patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)), patch(
        "bot_helpers._pulse_reply_keyboard", new=_pulse
    ):
        from handlers.wizard import receive_dest_type

        # Extras «Создать топик» off → skip streamer-topic step, finish on DM.
        await receive_dest_type(update, ctx)
    cap.assert_turn("wizard_template_typo_no_dest")


async def _scenario_wizard_dest_streamer_topic(db) -> None:
    """§2.11 DM → Create streamer topic — inline Back above Done (default off)."""
    from handlers.wizard import (
        _wz,
        receive_dest_streamer_topic,
        receive_dest_type,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "message_template": "Live {username}",
            "alert_type": "live",
            "adv_want_streamer_topic": True,
        },
    )

    update, query = _cb_update(_FREE_UID, "dest:dm", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_STREAMER_TOPIC"]
    assert ctx.user_data.get("dest_type") == "dm"
    assert ctx.user_data.get("streamer_topic_enabled") is True
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    cbs = [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    assert "dest_topic:back" in cbs
    assert "dest_topic:done" in cbs
    assert "dest_topic:icon" in cbs  # Extras checkbox seeds enabled → icon row
    assert cbs.index("dest_topic:back") < cbs.index("dest_topic:done")
    cap.assert_turn("wizard_dest_streamer_topic")

    # Toggle OFF (was seeded on) without Premium — just unchecks.
    update, _query = _cb_update(_FREE_UID, "dest_topic:toggle", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ), patch("premium_handlers.send_premium_screen", new=AsyncMock()):
        state = await receive_dest_streamer_topic(update, ctx)
    assert state == _wz()["DEST_STREAMER_TOPIC"]
    assert ctx.user_data.get("streamer_topic_enabled") is False

    # Back → destination picker.
    update, _query = _cb_update(_FREE_UID, "dest_topic:back", cap)
    cap.wrap(bot)
    state = await receive_dest_streamer_topic(update, ctx)
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data.get("dest_type") in (None, "unset")


async def _scenario_wizard_dest_streamer_topic_skipped(db) -> None:
    """§2.11 DM without Extras «Создать топик» — skip streamer-topic step, finish."""
    from telegram.ext import ConversationHandler

    from handlers.wizard import receive_dest_type

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "message_template": "Live {username}",
            "alert_type": "live",
            "advanced_options_done": True,
            "adv_want_streamer_topic": False,
        },
    )

    update, _query = _cb_update(_FREE_UID, "dest:dm", cap)
    cap.wrap(bot)

    async def _pulse(*_a, **_k):
        cap.note_pulse()

    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ), patch(
        "handlers.wizard.prem.can_enable_more_async",
        new=AsyncMock(return_value=True),
    ), patch("bot_helpers._pulse_reply_keyboard", new=_pulse):
        state = await receive_dest_type(update, ctx)
    assert state == ConversationHandler.END
    # Finish clears user_data; must not have stayed on DEST_STREAMER_TOPIC.
    assert ctx.user_data.get("streamer_topic_enabled") is not True
    cap.note_pulse()
    cap.assert_turn("wizard_dest_streamer_topic_skipped")


async def _scenario_wizard_dest_discord(db) -> None:
    """§2.11 Discord webhook destination — Cancel/Back on setup Reply keyboard."""
    from handlers.wizard import _wz, receive_dest_type

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "message_template": "Live {username}",
            "alert_type": "live",
        },
    )
    update, _query = _cb_update(_FREE_UID, "dest:discord", cap)
    cap.wrap(bot)
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    assert ctx.user_data.get("dest_type") == "discord"
    assert ctx.user_data.get("pin_message") is False
    setup = t("discord_setup", "ru")
    sent = [
        str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    ]
    assert any(setup in s for s in sent), sent
    cap.assert_turn("wizard_dest_discord")


async def _scenario_wizard_dest_webhook(db) -> None:
    """§2.11 universal Webhook destination — Cancel/Back on setup Reply keyboard."""
    from handlers.wizard import _wz, receive_dest_type

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "message_template": "Live {username}",
            "alert_type": "live",
        },
    )
    update, _query = _cb_update(_FREE_UID, "dest:webhook", cap)
    cap.wrap(bot)
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    assert ctx.user_data.get("dest_type") == "webhook"
    assert ctx.user_data.get("pin_message") is False
    assert ctx.user_data.get("delete_previous") is False
    # _FREE_UID locale is ru in flow-nav (same as discord dest scenario).
    from i18n import webhook_setup_html

    setup = webhook_setup_html("ru")
    sent = [
        str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    ]
    assert any(setup in s for s in sent), sent
    assert any("X-Bot-Signature" in s for s in sent), sent
    assert any("документация webhook" in s for s in sent), sent
    assert any(
        (c.kwargs.get("disable_web_page_preview") is True)
        for c in bot.send_message.await_args_list
        if setup in str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
    ), bot.send_message.await_args_list
    cap.assert_turn("wizard_dest_webhook")


async def _scenario_wizard_dest_test_skip_early(db) -> None:
    """§2.1b experiment test: no early dest → channel prompt."""
    from handlers.wizard import _wz, receive_alert_type

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, _query = _cb_update(_FREE_UID, "alert_type:live", cap)
    with (
        patch(
            "handlers.wizard._wizard_dest_early_variant",
            new=AsyncMock(return_value="test"),
        ),
        patch(
            "handlers.wizard._go_channel_prompt",
            new=AsyncMock(return_value=_wz()["CHANNEL"]),
        ) as channel,
        patch(
            "handlers.wizard._prompt_dest_step",
            new=AsyncMock(return_value=_wz()["DEST_TYPE"]),
        ) as dest_early,
    ):
        state = await receive_alert_type(update, ctx)
    assert state == _wz()["CHANNEL"]
    channel.assert_awaited()
    dest_early.assert_not_awaited()
    cap.note_pulse()
    cap.assert_turn("wizard_dest_test_skip_early")


async def _scenario_wizard_dest_early_only(db) -> None:
    """§2.1b early_only: required early dest (no Skip); final dest auto-finishes."""
    from handlers.wizard import (
        _prompt_dest_step,
        _wz,
        receive_alert_type,
        receive_dest_type,
    )
    from i18n import t as tr

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, query = _cb_update(_FREE_UID, "alert_type:live", cap)
    with patch(
        "handlers.wizard._wizard_dest_early_variant",
        new=AsyncMock(return_value="early_only"),
    ):
        state = await receive_alert_type(update, ctx)
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data.get("dest_phase") == "early"
    early_text = tr("dest_prompt_early_required", "ru")
    edited = str(
        query.edit_message_text.await_args.args[0]
        if query.edit_message_text.await_args.args
        else query.edit_message_text.await_args.kwargs.get("text") or ""
    )
    assert early_text in edited
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    cbs = [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    assert "dest:skip" not in cbs
    assert "dest:dm" in cbs
    cap.note_pulse()
    cap.assert_turn("wizard_dest_early_only")

    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    with patch(
        "handlers.wizard._wizard_dest_early_variant",
        new=AsyncMock(return_value="early_only"),
    ):
        state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_TYPE"]

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "dest_type": "dm",
            "pending_chat_id": _FREE_UID,
            "message_template": "hi {url}",
            "twitch_username": "streamer",
            "twitch_user_id": "1",
            "wizard_dest_early_variant": "early_only",
            "adv_want_streamer_topic": True,
        },
    )
    update = _msg_update(_FREE_UID, "next", cap)
    with patch(
        "handlers.wizard._go_streamer_topic_prompt",
        new=AsyncMock(return_value=_wz()["DEST_STREAMER_TOPIC"]),
    ) as finish:
        state = await _prompt_dest_step(update, ctx, "ru")
    assert state == _wz()["DEST_STREAMER_TOPIC"]
    finish.assert_awaited()
    cap.note_pulse()
    cap.assert_turn("wizard_dest_early_only_finish")


async def _scenario_wizard_dest_early_skip(db) -> None:
    """§2.1b early dest after alert type — Skip → Twitch channel; channel/group bind."""
    from handlers.wizard import _wz, receive_alert_type, receive_dest_type
    from i18n import t as tr
    from telegram import InlineKeyboardMarkup

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, query = _cb_update(_FREE_UID, "alert_type:live", cap)
    with (
        patch(
            "handlers.wizard._wizard_dest_early_variant",
            new=AsyncMock(return_value="control"),
        ),
        patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)),
    ):
        state = await receive_alert_type(update, ctx)
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data.get("dest_phase") == "early"
    early_text = tr("dest_prompt_early", "ru")
    edited = str(query.edit_message_text.await_args.args[0]
                 if query.edit_message_text.await_args.args
                 else query.edit_message_text.await_args.kwargs.get("text") or "")
    assert early_text in edited
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    cbs = [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    assert "dest:skip" in cbs
    assert "dest:channel" in cbs
    assert "dest:group" in cbs
    assert "dest:draft" not in cbs
    assert "dest:chat" not in cbs
    # Inline dest picker; Reply Cancel from wizard/main menu covers escape.
    cap.note_pulse()
    cap.assert_turn("wizard_dest_early")

    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    cap.wrap(bot)
    cap.wrap_message(update.effective_message)
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["CHANNEL"]
    assert ctx.user_data.get("dest_early_set") is None
    cap.assert_turn("wizard_dest_early_skip")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application, {"dest_phase": "early", "alert_type": "live"})
    update, query = _cb_update(_FREE_UID, "dest:channel", cap)
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    assert ctx.user_data.get("dest_type") == "channel"
    assert ctx.user_data.get("pending_dest_add", {}).get("for_channel") is True
    prompt = tr("dest_request_channel_prompt", "ru")
    edited = ""
    if query.edit_message_text.await_args:
        edited = str(
            query.edit_message_text.await_args.args[0]
            if query.edit_message_text.await_args.args
            else query.edit_message_text.await_args.kwargs.get("text") or ""
        )
    assert prompt in edited or any(
        prompt in str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    )
    req_markup = None
    if query.edit_message_text.await_args:
        req_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    if req_markup is None:
        for c in bot.send_message.await_args_list:
            rm = c.kwargs.get("reply_markup")
            if isinstance(rm, InlineKeyboardMarkup):
                req_markup = rm
                break
    assert isinstance(req_markup, InlineKeyboardMarkup)
    urls = [b.url or "" for row in req_markup.inline_keyboard for b in row]
    req_cbs = [b.callback_data or "" for row in req_markup.inline_keyboard for b in row]
    assert any("startchannel" in u for u in urls), urls
    assert "dest_req:pick" in req_cbs
    assert "wizard_nav:cancel" in req_cbs
    # Early dest: Cancel only (Back is for final phase).
    assert "wizard_nav:back" not in req_cbs
    cap.assert_turn("wizard_dest_request_channel")

    update, query = _cb_update(_FREE_UID, "dest:group", cap)
    ctx = _ctx(application, {"dest_phase": "early", "alert_type": "live"})
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    assert ctx.user_data.get("dest_type") == "group"
    req_markup = None
    if query.edit_message_text.await_args:
        req_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert isinstance(req_markup, InlineKeyboardMarkup)
    urls = [b.url or "" for row in req_markup.inline_keyboard for b in row]
    req_cbs = [b.callback_data or "" for row in req_markup.inline_keyboard for b in row]
    assert any("startgroup" in u for u in urls), urls
    assert "dest_req:pick" in req_cbs
    assert "wizard_nav:cancel" in req_cbs
    assert "wizard_nav:back" not in req_cbs
    assert tr("dest_request_group_prompt", "ru") in str(
        query.edit_message_text.await_args.args[0]
        if query.edit_message_text.await_args.args
        else query.edit_message_text.await_args.kwargs.get("text") or ""
    )
    cap.assert_turn("wizard_dest_request_group")

    # Final dest channel/group bind includes Back to previous step.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "dest_phase": "final",
            "alert_type": "live",
            "twitch_username": "x",
            "twitch_user_id": "1",
            "message_template": "{title}",
        },
    )
    update, query = _cb_update(_FREE_UID, "dest:group", cap)
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    req_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert isinstance(req_markup, InlineKeyboardMarkup)
    req_cbs = [b.callback_data or "" for row in req_markup.inline_keyboard for b in row]
    assert "dest_req:pick" in req_cbs
    assert "wizard_nav:back" in req_cbs
    assert "wizard_nav:cancel" in req_cbs
    cap.assert_turn("wizard_dest_request_group_final")


async def _scenario_wizard_dest_waiting_bot(db) -> None:
    """§2.1b channel/group bind fails → dest_waiting_bot; my_chat_member retry continues."""
    from handlers.wizard import (
        _bind_telegram_dest,
        _wz,
        retry_pending_dest_wait,
    )
    from i18n import t as tr
    from telegram.constants import ChatType
    from telegram.error import Forbidden

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    chat_id = -100555666777

    application, bot = _app(db)
    bot.get_chat = AsyncMock(side_effect=Forbidden("bot not in chat"))
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "shared", cap)
    ctx = _ctx(
        application,
        {
            "dest_phase": "early",
            "alert_type": "live",
            "dest_type": "channel",
            "request_chat_for_channel": True,
        },
    )
    state = await _bind_telegram_dest(
        update, ctx, chat_id=chat_id, thread_id=None, expected="channel"
    )
    assert state == _wz()["DEST_CHAT"]
    pending = ctx.user_data.get("pending_dest_wait") or {}
    assert int(pending.get("chat_id") or 0) == chat_id
    assert int(pending.get("user_id") or 0) == _FREE_UID
    waiting = tr("dest_waiting_bot", "ru")
    replied = [
        str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.await_args_list
    ]
    assert any(waiting in s for s in replied), replied
    # Wait screen is text-only; Cancel/Back stay on prior wizard Reply keyboard.
    cap.note_pulse()
    cap.assert_turn("wizard_dest_waiting_bot")

    bot.get_chat = AsyncMock(
        return_value=SimpleNamespace(id=chat_id, type=ChatType.CHANNEL)
    )
    with patch(
        "handlers.wizard._user_can_manage_chat",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard._send_test",
        new=AsyncMock(return_value=None),
    ):
        handled = await retry_pending_dest_wait(
            ctx, chat_id, actor_user_id=_FREE_UID
        )
    assert handled is True
    assert "pending_dest_wait" not in ctx.user_data
    assert ctx.user_data.get("dest_early_set") is True
    assert int(ctx.user_data.get("pending_chat_id") or 0) == chat_id
    channel_prompt = tr("new_sub_prompt", "ru")
    sent = [
        str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    ]
    assert any(channel_prompt in s for s in sent), sent
    cap.assert_turn("wizard_dest_waiting_bot_retry")


async def _scenario_wizard_dest_selection_abandoned(db) -> None:
    """PostHog dest_chat_selection_abandoned on cancel / back; not on successful bind."""
    from bot import cancel
    from handlers.wizard import (
        _DEST_BIND_BLOCK_REASON,
        _bind_telegram_dest,
        _wz,
        wizard_back,
    )
    from telegram.constants import ChatType
    from telegram.error import Forbidden

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    chat_id = -100555666700
    sub_id = 2044

    # 1) Cancel while pending_dest_add → user_cancelled, chat_id=0.
    application, bot = _app(db)
    application.job_queue = MagicMock()
    application.job_queue.get_jobs_by_name = MagicMock(return_value=[])
    application.job_queue.run_once = MagicMock()
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "cancel", cap)
    ctx = _ctx(
        application,
        {
            "dest_type": "group",
            "edit_sub_id": sub_id,
            "pending_dest_add": {"user_id": _FREE_UID, "for_channel": False},
        },
    )
    ctx.job_queue = application.job_queue
    with patch("handlers.wizard.analytics.capture") as capture:
        from telegram.ext import ConversationHandler

        state = await cancel(update, ctx)
    assert state == ConversationHandler.END
    abandon = [
        c
        for c in capture.call_args_list
        if c.args and c.args[1] == "dest_chat_selection_abandoned"
    ]
    assert len(abandon) == 1, capture.call_args_list
    props = abandon[0].args[2]
    assert props["reason"] == "user_cancelled"
    assert int(props["chat_id"]) == 0
    assert int(props["subscription_id"]) == sub_id
    assert abandon[0].args[0] == _FREE_UID

    # 2) test_send fail then cancel → still user_cancelled (cancel wins).
    application2, bot2 = _app(db)
    application2.job_queue = MagicMock()
    application2.job_queue.get_jobs_by_name = MagicMock(return_value=[])
    application2.job_queue.run_once = MagicMock()
    bot2.get_chat = AsyncMock(
        return_value=SimpleNamespace(id=chat_id, type=ChatType.CHANNEL)
    )
    cap2 = _BotCapture()
    cap2.wrap(bot2)
    update2 = _msg_update(_FREE_UID, "shared", cap2)
    ctx2 = _ctx(
        application2,
        {
            "dest_type": "channel",
            "edit_sub_id": sub_id,
            "pending_dest_add": {"user_id": _FREE_UID, "for_channel": True},
            "request_chat_for_channel": True,
        },
    )
    ctx2.job_queue = application2.job_queue
    with patch(
        "handlers.wizard._user_can_manage_chat",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard._send_test",
        new=AsyncMock(return_value=Forbidden("not enough rights")),
    ), patch("handlers.wizard.analytics.capture") as capture2:
        await _bind_telegram_dest(
            update2, ctx2, chat_id=chat_id, thread_id=None, expected="channel"
        )
        assert ctx2.user_data.get(_DEST_BIND_BLOCK_REASON) == "no_publish_rights"
        cancel_update = _msg_update(_FREE_UID, "cancel", cap2)
        await cancel(cancel_update, ctx2)
    abandon2 = [
        c
        for c in capture2.call_args_list
        if c.args and c.args[1] == "dest_chat_selection_abandoned"
    ]
    assert len(abandon2) == 1, capture2.call_args_list
    assert abandon2[0].args[2]["reason"] == "user_cancelled"

    # 3) note no_publish_rights + Back from DEST_CHAT → no_publish_rights.
    application3, bot3 = _app(db)
    application3.job_queue = MagicMock()
    application3.job_queue.get_jobs_by_name = MagicMock(return_value=[])
    application3.job_queue.run_once = MagicMock()
    cap3 = _BotCapture()
    cap3.wrap(bot3)
    ctx3 = _ctx(
        application3,
        {
            "dest_type": "channel",
            "edit_sub_id": sub_id,
            "wizard_back_state": _wz()["DEST_CHAT"],
            "pending_dest_wait": {
                "chat_id": chat_id,
                "thread_id": None,
                "user_id": _FREE_UID,
            },
            _DEST_BIND_BLOCK_REASON: "no_publish_rights",
            "dest_bind_block_chat_id": chat_id,
        },
    )
    ctx3.job_queue = application3.job_queue
    update3, _q = _cb_update(_FREE_UID, "wizard_nav:back", cap3)
    with patch("handlers.wizard.analytics.capture") as capture3, patch(
        "handlers.wizard._prompt_dest_step",
        new=AsyncMock(return_value=_wz()["DEST_TYPE"]),
    ):
        await wizard_back(update3, ctx3)
    abandon3 = [
        c
        for c in capture3.call_args_list
        if c.args and c.args[1] == "dest_chat_selection_abandoned"
    ]
    assert len(abandon3) == 1, capture3.call_args_list
    props3 = abandon3[0].args[2]
    assert props3["reason"] == "no_publish_rights"
    assert int(props3["chat_id"]) == chat_id
    assert int(props3["subscription_id"]) == sub_id

    # 4) Successful bind → no abandon event.
    application4, bot4 = _app(db)
    application4.job_queue = MagicMock()
    application4.job_queue.get_jobs_by_name = MagicMock(return_value=[])
    application4.job_queue.run_once = MagicMock()
    bot4.get_chat = AsyncMock(
        return_value=SimpleNamespace(id=chat_id, type=ChatType.CHANNEL)
    )
    cap4 = _BotCapture()
    cap4.wrap(bot4)
    update4 = _msg_update(_FREE_UID, "shared", cap4)
    ctx4 = _ctx(
        application4,
        {
            "dest_phase": "early",
            "alert_type": "live",
            "dest_type": "channel",
            "edit_sub_id": sub_id,
            "pending_dest_add": {"user_id": _FREE_UID, "for_channel": True},
            "request_chat_for_channel": True,
        },
    )
    ctx4.job_queue = application4.job_queue
    with patch(
        "handlers.wizard._user_can_manage_chat",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard._send_test",
        new=AsyncMock(return_value=None),
    ), patch(
        "handlers.wizard._continue_after_dest_bound",
        new=AsyncMock(return_value=_wz()["CHANNEL"]),
    ), patch("handlers.wizard.analytics.capture") as capture4:
        state4 = await _bind_telegram_dest(
            update4, ctx4, chat_id=chat_id, thread_id=None, expected="channel"
        )
    assert state4 == _wz()["CHANNEL"]
    abandon4 = [
        c
        for c in capture4.call_args_list
        if c.args and c.args[1] == "dest_chat_selection_abandoned"
    ]
    assert abandon4 == []
    assert "pending_dest_add" not in ctx4.user_data
    assert _DEST_BIND_BLOCK_REASON not in ctx4.user_data


async def _scenario_wizard_dest_bind_already_member(db) -> None:
    """§2.1b startgroup when bot already in group → /start bind completes pending_dest_add."""
    from handlers.wizard import (
        _wz,
        try_handle_group_dest_bind_start,
        retry_pending_dest_wait,
    )
    from telegram.constants import ChatType

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    chat_id = -100555666888
    application, bot = _app(db)
    bot.get_chat = AsyncMock(
        return_value=SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP)
    )
    application.bot_data["main_conv"] = SimpleNamespace(
        _conversations={(_FREE_UID, _FREE_UID): _wz()["DEST_CHAT"]}
    )
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "dest_phase": "final",
            "alert_type": "live",
            "twitch_username": "x",
            "twitch_user_id": "1",
            "message_template": "{title}",
            "dest_type": "group",
            "pending_dest_add": {"user_id": _FREE_UID, "for_channel": False},
            "advanced_options_done": True,
            "adv_want_delete": False,
        },
    )
    update = _msg_update(_FREE_UID, "/start@twitchbot_game bind", cap)
    update.effective_chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP)
    update.effective_message.chat_id = chat_id
    update.effective_message.message_id = 77
    with patch(
        "handlers.wizard._user_can_manage_chat",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard._send_test",
        new=AsyncMock(return_value=None),
    ), patch(
        "bot_helpers.delete_chat_message",
        new=AsyncMock(),
    ):
        handled = await try_handle_group_dest_bind_start(update, ctx)
    assert handled is True
    # Extras skipped delete → finish clears wizard user_data and ends the conv.
    assert "pending_dest_add" not in ctx.user_data
    assert (_FREE_UID, _FREE_UID) not in application.bot_data[
        "main_conv"
    ]._conversations


async def _scenario_wizard_dest_pick_existing(db) -> None:
    """§2.1b inline «bot already there» → @/link/forward hint, both bind buttons inline."""
    from handlers.wizard import _wz, open_dest_request_chat
    from i18n import t as tr
    from telegram import InlineKeyboardMarkup

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "dest_phase": "early",
            "alert_type": "live",
            "dest_type": "group",
            "request_chat_for_channel": False,
            "pending_dest_add": {"user_id": _FREE_UID, "for_channel": False},
        },
    )
    update, query = _cb_update(_FREE_UID, "dest_req:pick", cap)
    state = await open_dest_request_chat(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    hint = tr("dest_request_pick_hint", "ru")
    edited = ""
    if query.edit_message_text.await_args:
        edited = str(
            query.edit_message_text.await_args.args[0]
            if query.edit_message_text.await_args.args
            else query.edit_message_text.await_args.kwargs.get("text") or ""
        )
    assert hint in edited
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert isinstance(markup, InlineKeyboardMarkup)
    cbs = [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    urls = [b.url or "" for row in markup.inline_keyboard for b in row]
    assert "dest_req:pick" in cbs
    assert any("startgroup" in u for u in urls), urls
    assert "wizard_nav:cancel" in cbs
    cap.assert_turn("wizard_dest_pick_existing")


async def _scenario_wizard_dest_private_start_bind_resume(db) -> None:
    """Private /start bind must keep wizard and show inline bind keyboard (not wipe)."""
    from bot import start
    from handlers.wizard import _wz
    from i18n import t as tr
    from telegram import InlineKeyboardMarkup

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    wizard_ud = {
        "dest_phase": "final",
        "alert_type": "live",
        "twitch_username": "x",
        "twitch_user_id": "1",
        "message_template": "{title}",
        "dest_type": "group",
        "request_chat_for_channel": False,
        "pending_dest_add": {"user_id": _FREE_UID, "for_channel": False},
    }
    ctx = _ctx(application, dict(wizard_ud))
    ctx.args = ["bind"]
    update = _msg_update(_FREE_UID, "/start bind", cap)
    state = await start(update, ctx)
    assert state == _wz()["DEST_CHAT"]
    assert ctx.user_data.get("twitch_username") == "x"
    assert ctx.user_data.get("pending_dest_add", {}).get("for_channel") is False
    hint = tr("dest_request_pick_hint", "ru")
    replied = [
        str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.await_args_list
    ]
    assert any(hint in s for s in replied), replied
    markup = None
    for c in update.effective_message.reply_text.await_args_list:
        rm = c.kwargs.get("reply_markup")
        if isinstance(rm, InlineKeyboardMarkup):
            markup = rm
            break
    assert isinstance(markup, InlineKeyboardMarkup)
    cbs = [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    urls = [b.url or "" for row in markup.inline_keyboard for b in row]
    assert "dest_req:pick" in cbs
    assert any("startgroup" in u for u in urls), urls
    assert "wizard_nav:back" in cbs
    cap.assert_turn("wizard_dest_private_start_bind")


async def _scenario_wizard_dest_retry_sets_delete_old_state(db) -> None:
    """Final my_chat_member bind must move ConversationHandler to DELETE_OLD."""
    from handlers.wizard import _wz, retry_pending_dest_wait
    from telegram.constants import ChatType

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    chat_id = -100555666999
    application, bot = _app(db)
    bot.get_chat = AsyncMock(
        return_value=SimpleNamespace(id=chat_id, type=ChatType.CHANNEL)
    )
    application.bot_data["main_conv"] = SimpleNamespace(
        _conversations={(_FREE_UID, _FREE_UID): _wz()["DEST_CHAT"]}
    )
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "dest_phase": "final",
            "alert_type": "live",
            "twitch_username": "x",
            "twitch_user_id": "1",
            "message_template": "{title}",
            "dest_type": "channel",
            "pending_dest_wait": {
                "chat_id": chat_id,
                "thread_id": None,
                "user_id": _FREE_UID,
            },
            # Force the Yes/No delete-old screen (not skip via extras).
            "advanced_options_done": False,
        },
    )
    with patch(
        "handlers.wizard._user_can_manage_chat",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard._send_test",
        new=AsyncMock(return_value=None),
    ), patch(
        "handlers.wizard.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        handled = await retry_pending_dest_wait(
            ctx, chat_id, actor_user_id=_FREE_UID
        )
    assert handled is True
    assert application.bot_data["main_conv"]._conversations.get(
        (_FREE_UID, _FREE_UID)
    ) == _wz()["DELETE_OLD"]
    cap.assert_turn("wizard_dest_retry_delete_old")


async def _scenario_wizard_dest_continue(db) -> None:
    """§2.11 final dest — Continue when early dest already ready."""
    from handlers.wizard import _prompt_dest_step, _wz, receive_dest_type

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(
        application,
        {
            "alert_type": "live",
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "message_template": "Live {username}",
            "dest_type": "dm",
            "pending_chat_id": _FREE_UID,
            "dest_early_set": True,
            "advanced_options_done": True,
            "adv_want_streamer_topic": True,
            "strip_name_mentions": False,
            "attach_chat_button": False,
            "disable_link_preview": True,
        },
    )
    update = _msg_update(_FREE_UID, "x", cap)
    state = await _prompt_dest_step(update, ctx, "ru")
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data.get("dest_phase") == "final"
    dest_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "dest:channel" in dest_cbs
    assert "dest:group" in dest_cbs
    assert "dest:draft" not in dest_cbs
    assert dest_cbs[-1] == "dest:continue"
    cap.note_pulse()
    cap.assert_turn("wizard_dest_final_continue_btn")

    update, _query = _cb_update(_FREE_UID, "dest:continue", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ), patch(
        "handlers.wizard.prem.can_enable_more_async",
        new=AsyncMock(return_value=True),
    ):
        state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_STREAMER_TOPIC"]
    cap.assert_turn("wizard_dest_continue")


async def _scenario_wizard_draft_resume(db) -> None:
    """§2 New subscription with unfinished draft → edit / create-new."""
    from handlers.wizard import _wz, receive_draft_resume, start_new_subscription
    from i18n import t as tr

    uid = _FREE_UID + 77
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    sub_id = db.add_subscription(
        owner_id=uid,
        twitch_username="drafty",
        twitch_user_id="9001",
        message_template="hi",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(uid, btn("new", "ru"), cap)
    ctx = _ctx(application)
    state = await start_new_subscription(update, ctx)
    assert state == _wz()["DRAFT_RESUME"]
    prompt = tr("draft_resume_prompt", "ru")
    assert any(
        prompt in str(c.args[0] if c.args else c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.await_args_list
    )
    markup = update.effective_message.reply_text.await_args.kwargs.get("reply_markup")
    cbs = [b.callback_data or "" for row in markup.inline_keyboard for b in row]
    assert f"draft_resume:edit:{sub_id}" in cbs
    assert "draft_resume:continue" in cbs
    cap.note_pulse()
    cap.assert_turn("wizard_draft_resume_prompt")

    update, _query = _cb_update(uid, "draft_resume:continue", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        state = await receive_draft_resume(update, ctx)
    assert state == _wz()["ALERT_TYPE"]
    cap.assert_turn("wizard_draft_resume_continue")


async def _scenario_wizard_draft_remind_dm(db) -> None:
    """§12 unfinished-wizard remind DM → Доделать → draft resume (§2)."""
    from handlers.subscriptions import (
        offer_due_wizard_draft_reminds,
        on_wizard_draft_remind_go,
    )
    from handlers.wizard import _wz
    from i18n import t as tr
    from i18n import wizard_draft_remind_keyboard

    kb = wizard_draft_remind_keyboard("ru")
    assert markup_has_escape_hatch(kb)
    cbs = {
        b.callback_data
        for row in kb.inline_keyboard
        for b in row
        if b.callback_data
    }
    assert cbs == {"wizard_draft_remind:go", "dm_menu"}

    uid = _FREE_UID + 93
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    assert db.schedule_wizard_draft_remind_once(uid, 1) is True
    db.add_subscription(
        owner_id=uid,
        twitch_username="remindraft",
        twitch_user_id="93001",
        message_template="hi",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    ctx.bot = bot
    await offer_due_wizard_draft_reminds(ctx)
    assert bot.send_message.await_count == 1
    sent_markup = bot.send_message.await_args.kwargs.get("reply_markup")
    assert markup_has_escape_hatch(sent_markup)
    cap.note_pulse()
    cap.assert_turn("wizard_draft_remind_dm")

    update, query = _cb_update(uid, "wizard_draft_remind:go", cap)
    state = await on_wizard_draft_remind_go(update, ctx)
    bot.delete_message.assert_awaited()
    assert state == _wz()["DRAFT_RESUME"]
    prompt = tr("draft_resume_prompt", "ru")
    assert any(
        prompt
        in str(c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    )
    cap.note_pulse()
    cap.assert_turn("wizard_draft_remind_go")


async def _scenario_wizard_menu_keeps_session(db) -> None:
    """Opening List/Settings mid-wizard must not wipe create payload / yield save_failed."""
    from handlers.subscriptions import list_subscriptions
    from handlers.wizard import (
        PENDING_MENU_AFTER_CANCEL,
        _wz,
        open_pending_menu_after_cancel,
        reject_menu_during_subscription_setup,
        receive_dest_type,
    )
    from self_check.flow_nav import markup_has_escape_hatch

    application, bot = _app(db)
    sent: list[str] = []
    markups: list = []

    async def _send(chat_id, text, **kwargs):
        sent.append(text)
        markups.append(kwargs.get("reply_markup"))
        return SimpleNamespace(message_id=len(sent) + 1, chat_id=chat_id)

    bot.send_message = AsyncMock(side_effect=_send)
    conv = MagicMock()
    key = (_FREE_UID, _FREE_UID)
    conv._get_key = MagicMock(return_value=key)
    conv._conversations = {key: _wz()["DEST_TYPE"]}
    application.bot_data["main_conv"] = conv
    ctx = _ctx(
        application,
        {
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "message_template": "Live {streamer}",
            "alert_type": "live",
            "dest_phase": "final",
        },
    )
    update = _msg_update(_FREE_UID, btn("list", "ru"))
    assert await reject_menu_during_subscription_setup(
        update, ctx, menu_key="list"
    ) is True
    update.effective_message.reply_text.assert_awaited()
    call_kwargs = update.effective_message.reply_text.await_args.kwargs
    markup = call_kwargs.get("reply_markup")
    assert markup_has_escape_hatch(markup), call_kwargs
    cancel_data = {
        cell.callback_data
        for row in (markup.inline_keyboard if markup else [])
        for cell in row
    }
    assert "wizard_nav:cancel" in cancel_data, cancel_data
    assert "wizard_nav:back" not in cancel_data, cancel_data
    replied = " ".join(
        str(a) for c in update.effective_message.reply_text.await_args_list for a in c.args
    )
    assert any(t("finish_setup_first", lang) in replied for lang in SUPPORTED_LOCALES), replied
    assert ctx.user_data.get("twitch_username") == "streamer"
    assert ctx.user_data.get(PENDING_MENU_AFTER_CANCEL) == "list"
    assert conv._conversations.get(key) == _wz()["DEST_TYPE"]

    await list_subscriptions(update, ctx)
    assert ctx.user_data.get("twitch_username") == "streamer"

    # Cancel → open the remembered List menu (conversation already ended).
    pending = ctx.user_data.pop(PENDING_MENU_AFTER_CANCEL)
    ctx.user_data.clear()
    conv._conversations.pop(key, None)
    await open_pending_menu_after_cancel(update, ctx, pending)
    assert any(
        t("no_subs", lang) in sent or t("list_type_pick", lang) in sent
        for lang in SUPPORTED_LOCALES
    ) or sent, sent

    # Safety net: empty payload at dest:dm → session-lost copy, not save_failed.
    ctx.user_data.clear()
    update, query = _cb_update(_FREE_UID, "dest:dm")
    await receive_dest_type(update, ctx)
    assert any(t("wizard_session_lost", lang) in sent for lang in SUPPORTED_LOCALES), sent
    assert not any(t("save_failed", lang) in sent for lang in SUPPORTED_LOCALES), sent
    bot.delete_message.assert_awaited()


async def _scenario_wizard_finish(db) -> None:
    from handlers.wizard import (
        receive_alert_type,
        receive_channel,
        receive_dest_type,
        receive_template,
        receive_advanced_options_next,
    )

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, _query = _cb_update(_FREE_UID, "alert_type:live", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    cap.wrap(bot)
    await receive_dest_type(update, ctx)
    update = _msg_update(_FREE_UID, "streamer", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_channel(update, ctx)
    update = _msg_update(_FREE_UID, "Live {streamer}", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_template(update, ctx)
    update, _query = _cb_update(_FREE_UID, "advopt:next", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)):
        await receive_advanced_options_next(update, ctx)
    # Commit template if still pending (Extras path may leave pending_template).
    if not ctx.user_data.get("message_template"):
        ctx.user_data["message_template"] = (
            ctx.user_data.get("pending_template") or "Live {streamer}"
        )
    ctx.user_data["dest_phase"] = "final"
    update, _query = _cb_update(_FREE_UID, "dest:dm", cap)
    cap.wrap(bot)

    from telegram.ext import ConversationHandler

    with patch(
        "handlers.wizard.prem.can_enable_more_async", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.alert_type_entitled",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ), patch(
        "streamer_telegram.prepare_streamer_telegram_for_setup",
        new=AsyncMock(return_value=""),
    ):
        from handlers.wizard import receive_dest_type

        # Extras «Создать топик» off → finish without streamer-topic step.
        state = await receive_dest_type(update, ctx)
    # The final DM step must actually finish and persist the subscription —
    # not just paint another screen with a Back button.
    assert state == ConversationHandler.END, state
    subs = db.get_subscriptions_by_owner(_FREE_UID)
    assert any(s.enabled and s.dest_type == "dm" for s in subs), subs
    cap.assert_turn("wizard_finish")


async def _scenario_wizard_editor_screen(db) -> None:
    """Create wizard: post-template draft editor → silent toggle → finish enables."""
    from handlers.subscriptions import on_edit_section
    from handlers.wizard import (
        _wz,
        on_wizard_draft_finish,
        on_wizard_draft_silent,
        receive_alert_type,
        receive_channel,
        receive_dest_type,
        receive_template,
    )
    from telegram.ext import ConversationHandler

    uid = _FREE_UID + 97
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)

    update, _query = _cb_update(uid, "alert_type:live", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    update, _query = _cb_update(uid, "dest:skip", cap)
    cap.wrap(bot)
    await receive_dest_type(update, ctx)
    update = _msg_update(uid, "streamer", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_channel(update, ctx)
    update = _msg_update(uid, "Live {username} {url}", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        state = await receive_template(update, ctx)
    assert state == ConversationHandler.END, state

    drafts = [
        s
        for s in db.get_subscriptions_by_owner(uid)
        if getattr(s, "wizard_draft", False)
    ]
    assert drafts, "expected a wizard draft subscription"
    draft = max(drafts, key=lambda s: int(s.id))
    assert draft.enabled is False
    assert draft.dest_type == "unset"

    # Wizard settings screen: editor rows + finish on root; silent/topic live
    # inside «Сообщение»; test hidden (no dest).
    cbs = _inline_callbacks(cap)
    assert f"wzfinish:{draft.id}" in cbs, cbs
    assert f"wzsilent:{draft.id}" not in cbs, cbs
    assert f"wztopic:{draft.id}" not in cbs, cbs
    assert f"edit_f:{draft.id}:dest" in cbs, cbs
    assert f"edit_sec:{draft.id}:message" in cbs, cbs
    assert f"edit_f:{draft.id}:test_alert" not in cbs, cbs
    assert any(
        t("wizard_editor_prompt", "ru") in text for text in cap.texts
    ), cap.texts

    # «Тихие уведомления» toggle persists on the draft and reshows the editor root.
    cap.markups.clear()
    cap.texts.clear()
    update, query = _cb_update(uid, f"wzsilent:{draft.id}", cap)
    cap.wrap(bot)
    await on_wizard_draft_silent(update, ctx)
    draft = db.get_subscription(draft.id, uid)
    assert draft.disable_notification is True
    cbs = _inline_callbacks(cap)
    assert f"wzfinish:{draft.id}" in cbs, cbs
    edited_text = query.edit_message_text.call_args.args[0]
    assert "Что изменить" in str(edited_text), edited_text

    # Section nav still works on the draft and Back returns to the editor root.
    cap.markups.clear()
    cap.texts.clear()
    update, query = _cb_update(uid, f"edit_sec:{draft.id}:message", cap)
    cap.wrap(bot)
    await on_edit_section(update, ctx)
    cbs = _inline_callbacks(cap)
    assert f"edit_sec:{draft.id}:root" in cbs, cbs
    assert f"wzsilent:{draft.id}" in cbs, cbs
    assert f"wztopic:{draft.id}" in cbs, cbs
    cap.markups.clear()
    cap.texts.clear()
    update, query = _cb_update(uid, f"edit_sec:{draft.id}:root", cap)
    cap.wrap(bot)
    await on_edit_section(update, ctx)
    cbs = _inline_callbacks(cap)
    assert f"wzfinish:{draft.id}" in cbs, cbs

    # «Завершить редактирование» without destination → final dest picker.
    cap.markups.clear()
    cap.texts.clear()
    update, query = _cb_update(uid, f"wzfinish:{draft.id}", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)):
        state = await on_wizard_draft_finish(update, ctx)
    assert state == _wz()["DEST_TYPE"], state
    cbs = _inline_callbacks(cap)
    assert "dest:dm" in cbs, cbs

    # Pick DM → draft enabled, wizard_draft cleared, silent kept, done keyboard.
    cap.markups.clear()
    cap.texts.clear()
    update, _query = _cb_update(uid, "dest:dm", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.alert_type_entitled",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        state = await receive_dest_type(update, ctx)
    assert state == ConversationHandler.END, state
    sub = db.get_subscription(draft.id, uid)
    assert sub.enabled is True
    assert getattr(sub, "wizard_draft", False) is False
    assert sub.dest_type == "dm"
    assert sub.disable_notification is True
    assert _markup_has_setup_test(cap.markups, draft.id)
    assert any(t("wizard_draft_done", "ru") in text for text in cap.texts), cap.texts


async def _scenario_wizard_edit_deletes_previous_card(db) -> None:
    """§2 / §4 — wizard and edit delete the previous bot card instead of leaving ✓."""
    from types import SimpleNamespace

    from bot_helpers import install_setup_ui_tracking, wrap_setup_handler
    from handlers.subscriptions import on_edit_pick, start_edit_template
    from handlers.wizard import (
        receive_alert_type,
        receive_channel,
        receive_dest_type,
        receive_template,
    )

    uid = _FREE_UID + 94
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {
        "id": "194",
        "login": "streamer",
        "display_name": "S",
    }
    twitch.is_twitch_url.return_value = False
    twitch.parse_team_name.return_value = None

    def _wrapped(fn):
        handler = SimpleNamespace(callback=fn)
        wrap_setup_handler(handler)
        return handler.callback

    def _assert_no_check_stub(cap: _BotCapture, step: str) -> None:
        assert not any(str(text).strip() == "✓" for text in cap.texts), (
            f"{step}: leftover ✓ stub in {cap.texts!r}"
        )

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    install_setup_ui_tracking(bot)
    ctx = _ctx(application)
    receive_alert_type_w = _wrapped(receive_alert_type)
    receive_dest_type_w = _wrapped(receive_dest_type)
    receive_channel_w = _wrapped(receive_channel)
    receive_template_w = _wrapped(receive_template)

    update, _query = _cb_update(uid, "alert_type:live", cap)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type_w(update, ctx)
    bot.delete_message.assert_awaited()
    _assert_no_check_stub(cap, "wizard_alert_type")
    cap.note_pulse()
    cap.assert_turn("wizard_setup_deletes_alert_type_card")

    deleted_after_type = bot.delete_message.await_count
    update, _query = _cb_update(uid, "dest:skip", cap)
    await receive_dest_type_w(update, ctx)
    assert bot.delete_message.await_count > deleted_after_type
    _assert_no_check_stub(cap, "wizard_dest_skip")
    cap.note_pulse()
    cap.assert_turn("wizard_setup_deletes_dest_card")

    deleted_after_dest = bot.delete_message.await_count
    update = _msg_update(uid, "streamer", cap)

    async def _reply_via_bot(*args, **kwargs):
        text = args[0] if args else kwargs.get("text")
        send_kwargs = {k: v for k, v in kwargs.items() if k != "text"}
        return await bot.send_message(uid, text, **send_kwargs)

    update.effective_message.reply_text = AsyncMock(side_effect=_reply_via_bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_channel_w(update, ctx)
    assert bot.delete_message.await_count > deleted_after_dest
    _assert_no_check_stub(cap, "wizard_channel_text")
    cap.note_pulse()
    cap.assert_turn("wizard_setup_deletes_channel_card")

    deleted_after_channel = bot.delete_message.await_count
    update = _msg_update(uid, "Live {streamer}", cap)
    update.effective_message.reply_text = AsyncMock(side_effect=_reply_via_bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_template_w(update, ctx)
    assert bot.delete_message.await_count > deleted_after_channel
    _assert_no_check_stub(cap, "wizard_template_text")
    cap.assert_turn("wizard_setup_deletes_template_card")

    sub_id = _seed_live_sub(db, uid)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    install_setup_ui_tracking(bot)
    ctx = _ctx(application)
    on_edit_pick_w = _wrapped(on_edit_pick)
    start_edit_template_w = _wrapped(start_edit_template)
    update, _query = _cb_update(uid, f"edit:{sub_id}", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_pick_w(update, ctx)
    # Inline edit menu; main reply keyboard stays as the escape hatch.
    cap.note_pulse()
    cap.assert_turn("subscriptions_edit_menu_before_delete")

    update, _query = _cb_update(uid, f"edit_f:{sub_id}:template", cap)
    await start_edit_template_w(update, ctx)
    bot.delete_message.assert_awaited()
    _assert_no_check_stub(cap, "edit_template")
    cap.note_pulse()
    cap.assert_turn("subscriptions_edit_deletes_menu_card")


async def _scenario_wizard_finish_only_setup_done(db) -> None:
    """§2 create finish: only «Настройка завершена», no short create line or alert preview."""
    from handlers.wizard import (
        receive_alert_type,
        receive_channel,
        receive_dest_type,
        receive_template,
        receive_advanced_options_next,
    )
    from telegram.ext import ConversationHandler

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, _query = _cb_update(_FREE_UID, "alert_type:live", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    cap.wrap(bot)
    await receive_dest_type(update, ctx)
    update = _msg_update(_FREE_UID, "streamer", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_channel(update, ctx)
    update = _msg_update(_FREE_UID, "Live {streamer}", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_template(update, ctx)
    update, _query = _cb_update(_FREE_UID, "advopt:next", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)):
        await receive_advanced_options_next(update, ctx)
    if not ctx.user_data.get("message_template"):
        ctx.user_data["message_template"] = (
            ctx.user_data.get("pending_template") or "Live {streamer}"
        )
    ctx.user_data["dest_phase"] = "final"
    cap.texts.clear()
    cap.markups.clear()
    update, query = _cb_update(_FREE_UID, "dest:dm", cap)
    cap.wrap(bot)

    with patch(
        "handlers.wizard.prem.can_enable_more_async", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.alert_type_entitled",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=False)
    ), patch(
        "streamer_telegram.prepare_streamer_telegram_for_setup",
        new=AsyncMock(return_value=""),
    ):
        state = await receive_dest_type(update, ctx)
    assert state == ConversationHandler.END, state
    finish_texts = list(cap.texts)
    bot.delete_message.assert_awaited()
    assert any("Настройка завершена" in text for text in finish_texts), finish_texts
    assert not any("Подписка создана" in text for text in finish_texts), finish_texts
    assert not any(text.strip() == "Live streamer" for text in finish_texts), finish_texts
    cap.assert_turn("wizard_finish_only_setup_done")


async def _scenario_wizard_dest_matrix_finish(db) -> None:
    """Every destination type must reach END and persist an enabled subscription.

    Regression guard for the silent-screen dead end: painting a screen with a
    Back button is not the same as finishing the wizard.
    """
    from contextlib import ExitStack

    from telegram.constants import ChatType
    from telegram.ext import ConversationHandler

    from handlers.wizard import _wz, receive_dest_chat, receive_dest_type
    from token_crypto import try_decrypt_secret

    base_ud = {
        "dest_phase": "final",
        "alert_type": "live",
        "twitch_username": "matrix",
        "twitch_user_id": "777",
        "message_template": "Live {username}",
        "advanced_options_done": True,
    }

    def _common_patches():
        return [
            patch(
                "handlers.wizard.prem.can_enable_more_async",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "handlers.wizard.prem.may_enable_subscription_async",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "handlers.wizard.prem.alert_type_entitled",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "handlers.wizard.prem.has_feature",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "handlers.wizard.prem.advanced_mode_on",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "streamer_telegram.prepare_streamer_telegram_for_setup",
                new=AsyncMock(return_value=""),
            ),
        ]

    async def _drive(
        uid: int,
        dest: str,
        payload: str | None = None,
        *,
        extra=(),
        chat_id: int | None = None,
        chat_type=None,
    ):
        db.upsert_user(uid)
        db.set_user_locale(uid, "ru")
        application, bot = _app(db)
        if chat_id is not None:
            bot.get_chat = AsyncMock(
                return_value=SimpleNamespace(id=chat_id, type=chat_type)
            )
        cap = _BotCapture()
        cap.wrap(bot)
        ctx = _ctx(application, dict(base_ud))
        update, _query = _cb_update(uid, f"dest:{dest}", cap)
        cap.wrap(bot)
        with ExitStack() as stack:
            for p in _common_patches():
                stack.enter_context(p)
            for p in extra:
                stack.enter_context(p)
            state = await receive_dest_type(update, ctx)
            if payload is not None:
                assert state == _wz()["DEST_CHAT"], (dest, state)
                update = _msg_update(uid, payload, cap)
                cap.wrap(bot)
                state = await receive_dest_chat(update, ctx)
        assert state == ConversationHandler.END, (dest, state)
        subs = db.get_subscriptions_by_owner(uid)
        assert len(subs) == 1, (dest, subs)
        assert subs[0].enabled and subs[0].dest_type == dest, (dest, subs[0])
        cap.assert_turn(f"wizard_dest_matrix_{dest}")
        return subs[0]

    # DM — the path that used to dead-end on the silent-publication screen.
    await _drive(_FREE_UID + 501, "dm")

    # Telegram channel.
    channel_uid = _FREE_UID + 502
    channel_id = -100555666801
    sub = await _drive(
        channel_uid,
        "channel",
        str(channel_id),
        chat_id=channel_id,
        chat_type=ChatType.CHANNEL,
        extra=[
            patch(
                "handlers.wizard._user_can_manage_chat",
                new=AsyncMock(return_value=True),
            ),
            patch("handlers.wizard._send_test", new=AsyncMock(return_value=None)),
        ],
    )
    assert sub.chat_id == channel_id, sub

    # Telegram group.
    group_uid = _FREE_UID + 503
    group_id = -100555666802
    sub = await _drive(
        group_uid,
        "group",
        str(group_id),
        chat_id=group_id,
        chat_type=ChatType.SUPERGROUP,
        extra=[
            patch(
                "handlers.wizard._user_can_manage_chat",
                new=AsyncMock(return_value=True),
            ),
            patch("handlers.wizard._send_test", new=AsyncMock(return_value=None)),
        ],
    )
    assert sub.chat_id == group_id, sub

    # Discord webhook.
    discord_url = "https://discord.com/api/webhooks/123/abc"
    sub = await _drive(
        _FREE_UID + 504,
        "discord",
        discord_url,
        extra=[
            patch(
                "discord_webhook.normalize_webhook_url",
                return_value=discord_url,
            ),
            patch("discord_webhook.test_webhook", return_value=None),
            patch(
                "handlers.wizard._post_discord_setup_sample",
                new=AsyncMock(),
            ),
        ],
    )
    assert sub.discord_webhook.startswith("enc:v2:"), sub
    assert try_decrypt_secret(sub.discord_webhook) == discord_url, sub

    # Outbound webhook.
    webhook_url = "https://example.com/hook"
    sub = await _drive(
        _FREE_UID + 505,
        "webhook",
        webhook_url,
        extra=[
            patch(
                "outbound_webhook.normalize_webhook_url",
                return_value=webhook_url,
            ),
            patch("outbound_webhook.generate_secret", return_value="s3cret"),
            patch("outbound_webhook.test_webhook", return_value=None),
            patch("max_bot.our_ingest_public_id_from_url", return_value=None),
            patch(
                "handlers.wizard._post_outbound_webhook_setup_sample",
                new=AsyncMock(),
            ),
        ],
    )
    assert sub.webhook_url.startswith("enc:v2:"), sub
    assert try_decrypt_secret(sub.webhook_url) == webhook_url, sub

    # Max messenger.
    max_uid = _FREE_UID + 506
    max_dest = SimpleNamespace(public_id="maxpid", kind="dm")
    sub = await _drive(
        max_uid,
        "max",
        "MAXCODE",
        extra=[
            patch(
                "max_bot.resolve_link_code",
                return_value=(max_dest, None, "code"),
            ),
            patch(
                "max_bot.peer_ids_for_destination",
                return_value=(max_uid, 0),
            ),
            patch("max_bot.send_plain_to_destination", return_value=None),
            patch.object(db, "consume_max_link_code", MagicMock()),
        ],
    )
    assert sub.chat_id == max_uid, sub
    assert sub.webhook_url == "maxpid", sub


async def _scenario_wizard_finish_after_autosave(db) -> None:
    """§2 create finish after silent draft autosave: one create summary, not two edit_updated."""
    from telegram.ext import ConversationHandler

    from handlers.wizard import _finish_subscription, _prompt_dest_step, _wz

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    # Pre-create a draft like autosave would (paused), then finish as create UX.
    draft_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="autosavechan",
        twitch_user_id="9001",
        message_template="Live {streamer}",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
        notify_on_live=True,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "dest:done", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "edit_sub_id": draft_id,
            "twitch_username": "autosavechan",
            "twitch_user_id": "9001",
            "message_template": "Live {streamer}",
            "dest_type": "dm",
            "alert_type": "live",
            "advanced_options_done": True,
        }
    )
    sent: list[str] = []

    async def _send(chat_id, text, **kwargs):
        sent.append(str(text))
        cap.markups.extend(markups_from_call(kwargs))
        return SimpleNamespace(message_id=len(sent) + 1, chat_id=chat_id)

    bot.send_message = AsyncMock(side_effect=_send)
    edited: list[str] = []

    async def _edit(text, **kwargs):
        edited.append(str(text))
        return None

    query.edit_message_text = AsyncMock(side_effect=_edit)

    with patch(
        "handlers.wizard.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.alert_type_entitled",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch(
        "streamer_telegram.prepare_streamer_telegram_for_setup",
        new=AsyncMock(return_value=""),
    ):
        state = await _finish_subscription(
            update, ctx, _FREE_UID, _FREE_UID, None
        )
    assert state == ConversationHandler.END
    edit_msgs = [m for m in sent if "обновлена" in m]
    assert not edit_msgs, edit_msgs
    assert any("autosavechan" in m for m in sent), sent
    assert edited == [], edited
    bot.delete_message.assert_awaited()
    assert not any("Подписка создана" in m for m in sent), sent
    assert any("Настройка завершена" in m for m in sent), sent
    saved = db.get_subscription(draft_id, _FREE_UID)
    assert saved is not None and saved.enabled is True
    assert any(
        (b.callback_data or "") == f"setup_test:{draft_id}"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ), cap.markups
    cap.assert_turn("wizard_finish_after_autosave_create_ux")


async def _scenario_wizard_final_dest_manual_template(db) -> None:
    """§2.11 manual template: late dest step stays final (no early Skip / restart)."""
    from handlers.wizard import _prompt_dest_step, _wz

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "dest_phase": "early",
            "manual_template": True,
            "message_template": "",
            "advanced_options_done": True,
            "dest_type": "dm",
            "alert_type": "live",
        }
    )
    state = await _prompt_dest_step(update, ctx, "ru")
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data["dest_phase"] == "final", ctx.user_data["dest_phase"]
    cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "dest:skip" not in cbs, cbs
    assert "dest:continue" in cbs, cbs
    assert not any("silent" in c for c in cbs), cbs
    cap.note_pulse()
    cap.assert_turn("wizard_final_dest_manual_template")

    # Manual template with empty text must still finish (text is asked per alert).
    from telegram.ext import ConversationHandler

    from handlers.wizard import receive_dest_type

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "dest:dm", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "twitch_username": "manualchan",
            "twitch_user_id": "9002",
            "message_template": "",
            "manual_template": True,
            "dest_type": "dm",
            "alert_type": "live",
            "advanced_options_done": True,
            "pending_chat_id": _FREE_UID,
        }
    )
    with patch(
        "handlers.wizard.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.alert_type_entitled",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.wizard.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch(
        "streamer_telegram.prepare_streamer_telegram_for_setup",
        new=AsyncMock(return_value=""),
    ):
        state = await receive_dest_type(update, ctx)
    assert state == ConversationHandler.END, state
    subs = db.get_subscriptions_by_owner(_FREE_UID)
    assert any(s.manual_template and s.enabled for s in subs), subs
    cap.assert_turn("wizard_final_dest_manual_template_finish")


def _markup_has_callback(markups, needle: str) -> bool:
    return any(
        (b.callback_data or "") == needle
        for m in markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )


def _markup_has_setup_test(markups, sub_id: int) -> bool:
    return _markup_has_callback(markups, f"setup_test:{int(sub_id)}")


def _markup_has_edit_continue(markups, sub_id: int) -> bool:
    return _markup_has_callback(markups, f"edit:{int(sub_id)}")


async def _scenario_setup_test_alert(db) -> None:
    """§2 setup_done / edit_updated: test-alert button only for stream alerts."""
    from telegram.ext import ConversationHandler

    from db.models import WatchPrefs, dump_category_watch_prefs
    from handlers.delivery import subscription_allows_setup_test
    from handlers.wizard import _finish_subscription, on_setup_test_alert

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    def _finish_ud(**extra):
        base = {
            "twitch_username": "testchan",
            "twitch_user_id": "7001",
            "message_template": "Live {streamer}",
            "dest_type": "dm",
            "advanced_options_done": True,
        }
        base.update(extra)
        return base

    async def _run_finish(user_data: dict, *, capture: _BotCapture):
        application, bot = _app(db)
        capture.wrap(bot)
        update, _query = _cb_update(_FREE_UID, "dest:done", capture)
        ctx = _ctx(application, user_data)
        sent: list[str] = []

        async def _send(chat_id, text, **kwargs):
            sent.append(str(text))
            capture.markups.extend(markups_from_call(kwargs))
            return SimpleNamespace(message_id=len(sent) + 1, chat_id=chat_id)

        bot.send_message = AsyncMock(side_effect=_send)
        with patch(
            "handlers.wizard.prem.may_enable_subscription_async",
            new=AsyncMock(return_value=True),
        ), patch(
            "handlers.wizard.prem.alert_type_entitled",
            new=AsyncMock(return_value=True),
        ), patch(
            "handlers.wizard.prem.has_feature",
            new=AsyncMock(return_value=False),
        ), patch(
            "streamer_telegram.prepare_streamer_telegram_for_setup",
            new=AsyncMock(return_value=""),
        ):
            state = await _finish_subscription(
                update, ctx, _FREE_UID, _FREE_UID, None
            )
        return state, sent

    # --- create live: button present ---
    live_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="testchan",
        twitch_user_id="7001",
        message_template="Live {streamer}",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
        notify_on_live=True,
    )
    cap = _BotCapture()
    state, sent = await _run_finish(
        _finish_ud(edit_sub_id=live_id, alert_type="live"), capture=cap
    )
    assert state == ConversationHandler.END
    assert any("Настройка завершена" in m for m in sent), sent
    assert not any("Подписка создана" in m for m in sent), sent
    assert _markup_has_setup_test(cap.markups, live_id), cap.markups
    cap.assert_turn("setup_test_create_live")

    # --- edit live: button on «Подписка обновлена» ---
    cap = _BotCapture()
    state, sent = await _run_finish(
        _finish_ud(
            edit_sub_id=live_id,
            wizard_edit=True,
            alert_type="live",
            dest_type="dm",
        ),
        capture=cap,
    )
    assert state == ConversationHandler.END
    assert any("обновлена" in m for m in sent), sent
    assert _markup_has_setup_test(cap.markups, live_id), cap.markups
    assert _markup_has_edit_continue(cap.markups, live_id), cap.markups
    cap.assert_turn("setup_test_edit_live")

    # --- game alert: gate + no button on finish ---
    game_prefs = dump_category_watch_prefs(
        WatchPrefs(categories=[{"id": "1", "name": "Art"}])
    )
    game_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="Just Chatting",
        twitch_user_id=f"cw:{_FREE_UID}:setuptest",
        message_template="Game {game}",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        enabled=True,
        notify_on_live=True,
        from_watch_suggest=True,
        category_watch_prefs=game_prefs,
    )
    game_sub = db.get_subscription(game_id, _FREE_UID)
    assert game_sub is not None
    assert not subscription_allows_setup_test(game_sub)
    cap = _BotCapture()
    state, sent = await _run_finish(
        _finish_ud(
            edit_sub_id=game_id,
            wizard_edit=True,
            alert_type="game",
            twitch_username="Just Chatting",
            twitch_user_id=f"cw:{_FREE_UID}:setuptest",
            message_template="Game {game}",
            category_watch_prefs=game_prefs,
            dest_type="dm",
        ),
        capture=cap,
    )
    assert state == ConversationHandler.END
    assert any("обновлена" in m for m in sent), sent
    assert not _markup_has_setup_test(cap.markups, game_id), cap.markups
    cap.assert_turn("setup_test_edit_game_no_button")

    # --- callback: stub when no streams ---
    from telegram.constants import ChatType

    application, bot = _app(db)
    twitch = application.bot_data["twitch"]
    twitch.get_live_streams = MagicMock(return_value={})
    twitch.get_videos_by_user = MagicMock(return_value=[])
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, f"setup_test:{live_id}", cap)
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    sent = []

    async def _send(chat_id, text, **kwargs):
        sent.append(str(text))
        cap.markups.extend(markups_from_call(kwargs))
        return SimpleNamespace(message_id=len(sent) + 1, chat_id=chat_id)

    bot.send_message = AsyncMock(side_effect=_send)
    with patch(
        "handlers.delivery._send_test",
        new=AsyncMock(return_value=None),
    ), patch(
        "dm_topics.resolve_alert_thread_id",
        new=AsyncMock(return_value=None),
    ):
        await on_setup_test_alert(update, ctx)
    query.answer.assert_awaited()
    assert any("Тестовое оповещение отправлено" in m for m in sent), sent
    cap.assert_turn("setup_test_callback_stub")


async def _scenario_wizard_custom_buttons(db) -> None:
    """§2 custom URL buttons — Cancel/Back; color is typed on the button line."""
    from handlers.wizard import (
        _go_custom_buttons_step,
        receive_wizard_custom_buttons_callback,
        receive_wizard_custom_buttons_text,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "advanced_options_done": True,
            "adv_want_buttons": True,
            "twitch_username": "streamer",
            "custom_buttons_list": [
                {"text": "A", "url": "https://example.com/a"},
                {"text": "B", "url": "https://example.com/b"},
            ],
            "custom_buttons": '[{"text":"A","url":"https://example.com/a"},'
            '{"text":"B","url":"https://example.com/b"}]',
        }
    )
    with patch(
        "handlers.custom_buttons_ui.maybe_entitled_custom_buttons",
        new=AsyncMock(return_value=True),
    ):
        await _go_custom_buttons_step(update, ctx, "ru")
    assert not any(
        (b.callback_data or "").startswith("advopt:style:")
        or (b.callback_data or "").endswith(":button_style")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("wizard_custom_buttons")

    update, _query = _cb_update(_FREE_UID, "cbtn:add", cap)
    await receive_wizard_custom_buttons_callback(update, ctx)
    cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "cbtn:list" in cbs
    cap.assert_turn("wizard_custom_buttons_add_prompt")

    update = _msg_update(
        _FREE_UID, "Go | https://example.com | Синий", cap
    )
    update.effective_message.entities = []
    await receive_wizard_custom_buttons_text(update, ctx)
    saved = ctx.user_data.get("custom_buttons_list") or []
    assert any(
        b.get("text") == "Go" and b.get("style") == "primary" for b in saved
    )
    cap.assert_turn("wizard_custom_buttons_color_saved")


async def _scenario_subscriptions_edit_custom_buttons(db) -> None:
    """§3/§4 edit — custom buttons list has Cancel; per-button color saves."""
    from handlers.subscriptions import (
        edit_menu,
        on_edit_pick,
        receive_edit_custom_buttons_callback,
        receive_edit_custom_buttons_text,
        start_edit_custom_buttons,
    )

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="streamer",
        twitch_user_id="100",
        message_template="hi",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        custom_buttons='[{"text":"A","url":"https://example.com/a"}]',
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    cap.wrap(bot)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_pick(update, ctx)
    assert not any(
        (b.callback_data or "") == f"edit_f:{sub_id}:button_style"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("subscriptions_edit_no_button_style_row")

    update, _query = _cb_update(
        _FREE_UID, f"edit_f:{sub_id}:custom_buttons", cap
    )
    with patch(
        "handlers.custom_buttons_ui.maybe_entitled_custom_buttons",
        new=AsyncMock(return_value=True),
    ):
        await start_edit_custom_buttons(update, ctx)
    cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "cbtn:cancel" in cbs
    cap.assert_turn("subscriptions_edit_custom_buttons")

    update, _query = _cb_update(_FREE_UID, "cbtn:add", cap)
    await receive_edit_custom_buttons_callback(update, ctx)
    cap.assert_turn("subscriptions_edit_custom_buttons_add_prompt")

    update = _msg_update(
        _FREE_UID, "Live | https://example.com/live | Красный", cap
    )
    update.effective_message.entities = []
    await receive_edit_custom_buttons_text(update, ctx)
    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None
    from custom_buttons import parse_custom_buttons

    stored = parse_custom_buttons(sub.custom_buttons)
    assert any(
        b.get("text") == "Live" and b.get("style") == "danger" for b in stored
    )
    cap.assert_turn("subscriptions_edit_custom_buttons_color_saved")
    assert db.delete_subscription(sub_id, _FREE_UID)


async def _scenario_wizard_drops_game(db) -> None:
    """§2.1 Drops catalog — Cancel/Back on wizard Reply keyboard."""
    from handlers.wizard import _go_drops_catalog_step

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data["alert_type"] = "drops"
    with (
        patch("handlers.drops.drops_feature_available", return_value=True),
        patch(
            "handlers.wizard.prem.has_feature",
            new=AsyncMock(return_value=True),
        ),
        patch("handlers.drops.list_active_drop_campaigns", return_value=[]),
    ):
        await _go_drops_catalog_step(update, ctx, "ru")
    cap.assert_turn("wizard_drops_catalog")


async def _scenario_wizard_game_alert(db) -> None:
    """§2/§6 Game alert — alert_type:game → watch categories with Cancel."""
    from handlers.wizard import receive_alert_type

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "alert_type:game", cap)
    update.effective_message = query.message
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    with (
        patch("handlers.watch.analytics.capture"),
        patch("handlers.watch._live_promo_streams", return_value=[]),
    ):
        await receive_alert_type(update, ctx)
    cap.assert_turn("wizard_game_alert_categories")


async def _scenario_wizard_game_alert_delivery(db) -> None:
    """§6 Game alert — after filters, delivery step (realtime vs hourly digest)."""
    from handlers.watch import receive_watch_filters_callback

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "watch_filt:next", cap)
    update.effective_message = query.message
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    ctx.user_data["watch_create_alert"] = True
    ctx.user_data["watch_categories"] = [{"id": "509658", "name": "Just Chatting"}]
    ctx.user_data["watch_want_tags"] = False
    ctx.user_data["watch_want_viewers"] = False
    ctx.user_data["watch_want_language"] = False
    ctx.user_data["watch_want_mature"] = False
    ctx.user_data["watch_exclude_mature"] = True
    state = await receive_watch_filters_callback(update, ctx)
    from bot import WATCH_DELIVERY

    assert state == WATCH_DELIVERY
    cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "watch_delivery:realtime" in cbs
    assert "watch_delivery:digest" in cbs
    assert "watch_nav:back" in cbs
    assert "watch_nav:cancel" in cbs
    cap.assert_turn("wizard_game_alert_delivery")


async def _scenario_wizard_release_alert(db) -> None:
    """§6.3 Release alerts — alert_type:release → game name prompt with Cancel + Steam import."""
    from handlers.release_watch import _wz
    from handlers.wizard import receive_alert_type
    from i18n import t

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "alert_type:release", cap)
    update.effective_message = query.message
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    with patch("handlers.release_watch.analytics.capture"):
        state = await receive_alert_type(update, ctx)
    assert state == _wz()["RELEASE_SEARCH"]
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "rel:cancel"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "rel:steam"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert t("release_btn_steam_import", "ru") in labels
    cap.assert_turn("wizard_release_alert_search")


async def _scenario_wizard_release_pick_pages(db) -> None:
    """§6.3 Release game pick — pages keep Cancel; › flips markup."""
    from handlers.release_watch import (
        _wz,
        receive_release_game_text,
        receive_release_pick,
    )
    from twitch import TwitchClient

    with db._conn() as conn:
        for i in range(12):
            conn.execute(
                """
                INSERT INTO igdb_games
                    (id, name, summary, first_release_date, total_rating_count)
                VALUES (?, ?, '', ?, 0)
                """,
                (1000 + i, f"PageGame {i}", 1_800_000_000 - i),
            )
        conn.commit()

    twitch = TwitchClient()
    twitch.bind_igdb_db(db)
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)

    async def _reply_text(*args, **kwargs):
        cap.markups.extend(markups_from_call(kwargs))
        status = MagicMock()

        async def _edit_text(*a, **kw):
            cap.markups.extend(markups_from_call(kw))
            return None

        status.edit_text = AsyncMock(side_effect=_edit_text)
        return status

    update = _msg_update(_FREE_UID, "PageGame", cap)
    update.effective_message.reply_text = AsyncMock(side_effect=_reply_text)
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    state = await receive_release_game_text(update, ctx)
    assert state == _wz()["RELEASE_PICK"]
    hits = ctx.user_data.get("release_search_hits") or []
    assert len(hits) > 5
    assert any(
        getattr(m, "inline_keyboard", None)
        and any((b.callback_data or "") == "rel:cancel" for row in m.inline_keyboard for b in row)
        and any((b.callback_data or "") == "rel:page:1" for row in m.inline_keyboard for b in row)
        for m in cap.markups
    )
    cap.assert_turn("wizard_release_pick_page0")

    update, query = _cb_update(_FREE_UID, "rel:page:1", cap)
    state = await receive_release_pick(update, ctx)
    assert state == _wz()["RELEASE_PICK"]
    query.edit_message_reply_markup.assert_awaited()
    assert any(
        getattr(m, "inline_keyboard", None)
        and any((b.callback_data or "") == "rel:cancel" for row in m.inline_keyboard for b in row)
        and any((b.callback_data or "") == "rel:page:0" for row in m.inline_keyboard for b in row)
        for m in cap.markups
    )
    cap.assert_turn("wizard_release_pick_page1")


async def _scenario_release_notify_delete(db) -> None:
    """§6.3 Fired release notify — Delete button removes the alert."""
    from db.models import (
        ReleasePlatformPref,
        ReleaseWatchPrefs,
        dump_release_watch_prefs,
    )
    from handlers.release_watch import (
        _release_delete_keyboard,
        on_release_delete,
    )

    db.upsert_user(_FREE_UID)
    prefs = ReleaseWatchPrefs(
        igdb_game_id=42,
        game_name="FlowNav Game",
        days_before=0,
        platforms=[
            ReleasePlatformPref(6, "PC", 1_800_000_000, "2027"),
        ],
        notified_keys=["6:1800000000"],
    )
    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="FlowNav Game",
        twitch_user_id="rel:42",
        message_template="release",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        enabled=False,
        notify_on_live=False,
        notify_on_end=False,
        notify_on_category_change=False,
        release_watch_prefs=dump_release_watch_prefs(prefs),
    )

    kb = _release_delete_keyboard(sub_id, "ru")
    assert kb.inline_keyboard[0][0].callback_data == f"rel:del:{sub_id}"
    assert "Удалить" in (kb.inline_keyboard[0][0].text or "")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, f"rel:del:{sub_id}", cap)
    query.message.photo = None
    with patch("handlers.release_watch.analytics.capture"):
        await on_release_delete(update, ctx := _ctx(application))
    assert db.get_subscription(sub_id, _FREE_UID) is None
    query.edit_message_text.assert_awaited()
    _ = ctx


async def _scenario_subscriptions_edit_release(db) -> None:
    """§6.3 Release editor — days always; platforms only when date is known."""
    from db.models import (
        ReleasePlatformPref,
        ReleaseWatchPrefs,
        dump_release_watch_prefs,
    )
    from handlers.subscriptions import edit_menu, on_edit_pick

    db.upsert_user(_FREE_UID)

    unknown = ReleaseWatchPrefs(
        igdb_game_id=88,
        game_name="TBA Flow",
        days_before=3,
        platforms=[],
        date_unknown=True,
    )
    unknown_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="TBA Flow",
        twitch_user_id=f"rel:{_FREE_UID}:tba",
        message_template="release",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        notify_on_live=False,
        release_watch_prefs=dump_release_watch_prefs(unknown),
    )
    known = ReleaseWatchPrefs(
        igdb_game_id=89,
        game_name="Dated Flow",
        days_before=2,
        platforms=[ReleasePlatformPref(6, "PC", 2_000_000_000, "2030")],
        date_unknown=False,
    )
    known_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="Dated Flow",
        twitch_user_id=f"rel:{_FREE_UID}:dated",
        message_template="release",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        notify_on_live=False,
        release_watch_prefs=dump_release_watch_prefs(known),
    )

    def _edit_cbs(cap: _BotCapture) -> set[str]:
        return {
            b.callback_data or ""
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        }

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await edit_menu(_msg_update(_FREE_UID, btn("edit", "ru"), cap), ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{unknown_id}", cap)
    await on_edit_pick(update, ctx)
    cbs = _edit_cbs(cap)
    assert f"edit_r:{unknown_id}:days" in cbs
    assert f"edit_r:{unknown_id}:platforms" not in cbs
    cap.assert_turn("subscriptions_edit_release_unknown_date")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await edit_menu(_msg_update(_FREE_UID, btn("edit", "ru"), cap), ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{known_id}", cap)
    await on_edit_pick(update, ctx)
    cbs = _edit_cbs(cap)
    assert f"edit_r:{known_id}:days" in cbs
    assert f"edit_r:{known_id}:platforms" in cbs
    cap.assert_turn("subscriptions_edit_release_known_date")

    assert db.delete_subscription(unknown_id, _FREE_UID)
    assert db.delete_subscription(known_id, _FREE_UID)


async def _scenario_wizard_giveaways_hub(db) -> None:
    """§6.4 Giveaways — alert_type:giveaways → hub with close; stores has Back."""
    from handlers.giveaways import (
        GIVEAWAYS_BETA_ID,
        giveaways_hub_keyboard,
        on_giveaways_callback,
        open_giveaways_hub,
    )
    from handlers.wizard import receive_alert_type
    from i18n import t
    from telegram.ext import ConversationHandler

    application, bot = _app(db)
    application.job_queue = MagicMock()
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "alert_type:giveaways", cap)
    update.effective_message = query.message
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    db.set_beta_enrollment(_FREE_UID, GIVEAWAYS_BETA_ID, True)
    state = await receive_alert_type(update, ctx)
    assert state == ConversationHandler.END
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:close"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert t("giveaways_btn_stores", "ru") in labels
    assert t("giveaways_btn_platforms", "ru") in labels
    assert t("giveaways_btn_discount", "ru") in labels
    assert t("giveaways_btn_steam_import", "ru") in labels
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:steam"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_giveaways_hub")

    assert markup_has_escape_hatch(
        giveaways_hub_keyboard("ru", digest_enabled=False, show_fresh=False)
    )
    from handlers.giveaways import _discount_keyboard

    assert markup_has_escape_hatch(_discount_keyboard("ru"))

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:stores", cap)
    update.effective_message = query.message
    await on_giveaways_callback(update, _ctx(application))
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:hub"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:stores:all"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_giveaways_stores")

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:platforms", cap)
    update.effective_message = query.message
    await on_giveaways_callback(update, _ctx(application))
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:hub"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_giveaways_platforms")

    # open_giveaways_hub re-entry still has close
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:hub", cap)
    update.effective_message = query.message
    await open_giveaways_hub(update, _ctx(application))
    cap.assert_turn("wizard_giveaways_hub_reopen")


async def _scenario_wizard_giveaways_discount(db) -> None:
    """§6.4 Giveaways — discount % screen: Back/Clear + text 15 / 100."""
    from handlers.giveaways import (
        GIVEAWAYS_BETA_ID,
        GIVEAWAYS_DISCOUNT,
        cancel_giveaways_discount,
        on_giveaways_discount_clear,
        receive_giveaways_discount,
        start_giveaways_discount,
    )
    from telegram.ext import ConversationHandler

    application, bot = _app(db)
    application.job_queue = MagicMock()
    db.upsert_user(_FREE_UID)
    db.set_beta_enrollment(_FREE_UID, GIVEAWAYS_BETA_ID, True)
    db.upsert_giveaways_prefs(
        _FREE_UID, stores=["steam"], platforms=["pc"], digest_enabled=True
    )

    def _patch_pulse(cap: _BotCapture):
        async def _pulse(bot_arg, chat_id, lang, *, back=True):
            cap.note_pulse()

        return patch("handlers.giveaways._pulse_wizard_keyboard", new=_pulse)

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:discount", cap)
    update.effective_message = query.message
    with _patch_pulse(cap):
        state = await start_giveaways_discount(update, _ctx(application))
    assert state == GIVEAWAYS_DISCOUNT
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:hub"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:discount:clear"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_giveaways_discount")

    # 15% → store deal_cut_min=15 (deals with cut >= 15)
    cap = _BotCapture()
    msg_update = _msg_update(_FREE_UID, "15", cap)
    state = await receive_giveaways_discount(msg_update, _ctx(application))
    assert state == ConversationHandler.END
    prefs = db.get_giveaways_prefs(_FREE_UID)
    assert prefs is not None and prefs.deal_cut_min == 15
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:close"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_giveaways_discount_set_15")

    # Re-open discount, clear → free-only default
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:discount", cap)
    update.effective_message = query.message
    with _patch_pulse(cap):
        state = await start_giveaways_discount(update, _ctx(application))
    assert state == GIVEAWAYS_DISCOUNT
    cap.assert_turn("wizard_giveaways_discount_reopen")

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:discount:clear", cap)
    update.effective_message = query.message
    state = await on_giveaways_discount_clear(update, _ctx(application))
    assert state == ConversationHandler.END
    prefs = db.get_giveaways_prefs(_FREE_UID)
    assert prefs is not None and prefs.deal_cut_min is None
    cap.assert_turn("wizard_giveaways_discount_clear")

    # 100 → same as clear (free-only)
    cap = _BotCapture()
    msg_update = _msg_update(_FREE_UID, "100", cap)
    db.upsert_giveaways_prefs(
        _FREE_UID,
        stores=["steam"],
        platforms=["pc"],
        deal_cut_min=40,
    )
    state = await receive_giveaways_discount(msg_update, _ctx(application))
    assert state == ConversationHandler.END
    prefs = db.get_giveaways_prefs(_FREE_UID)
    assert prefs is not None and prefs.deal_cut_min is None
    cap.assert_turn("wizard_giveaways_discount_set_100")

    # Back to hub from discount screen
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "gv:discount", cap)
    update.effective_message = query.message
    with _patch_pulse(cap):
        await start_giveaways_discount(update, _ctx(application))
    cap.markups.clear()
    cap.pulsed_wizard = False
    update, query = _cb_update(_FREE_UID, "gv:hub", cap)
    update.effective_message = query.message
    state = await cancel_giveaways_discount(update, _ctx(application))
    assert state == ConversationHandler.END
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "gv:close"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_giveaways_discount_back_hub")


async def _scenario_menu_fullwidth_button_rows(db) -> None:
    """§1.4 / §8 — long labels stay full-width (Other / Settings / Subs / New→Other)."""
    from handlers.settings import open_other_menu, open_settings_menu
    from i18n import (
        other_menu_inline,
        settings_menu_inline,
        subscriptions_menu_inline,
    )

    def _rows(markup):
        return [
            [b.text for b in row]
            for row in (
                getattr(markup, "inline_keyboard", None)
                or getattr(markup, "keyboard", None)
                or []
            )
        ]

    for loc in SUPPORTED_LOCALES:
        other_rows = _rows(other_menu_inline(loc))
        assert len(other_rows[0]) == 2 and len(other_rows[1]) == 2
        assert len(other_rows[2]) == 2
        assert other_rows[3] == [btn("follow_monitor", loc)]
        assert other_rows[4] == [btn("watch", loc)]
        assert other_rows[5] == [btn("channel_stats", loc)]

        settings_rows = _rows(
            settings_menu_inline(loc, beta_enrolled=0, beta_total=0)
        )
        assert any(
            row == [btn("sys_notifications", loc)] for row in settings_rows
        )

        subs_rows = _rows(
            subscriptions_menu_inline(
                loc, delete=True, cart=True, pause_notifications=True
            )
        )
        assert subs_rows[0] == [btn("delete", loc)]
        assert [btn("cart", loc)] in subs_rows
        assert [btn("pause_notifications", loc)] in subs_rows

        new_other_rows = _rows(new_sub_other_keyboard(loc))
        assert new_other_rows[3] == [btn("follow_monitor", loc)]
        assert new_other_rows[4] == [btn("watch", loc)]
        assert new_other_rows[5] == [btn("channel_stats", loc)]

        legacy_other = _rows(other_menu(loc))
        assert legacy_other[3] == [btn("follow_monitor", loc)]
        assert legacy_other[4] == [btn("watch", loc)]
        assert legacy_other[5] == [btn("channel_stats", loc)]

        legacy_settings = _rows(
            settings_menu(loc, beta_enrolled=0, beta_total=0)
        )
        assert any(
            row == [btn("sys_notifications", loc)] for row in legacy_settings
        )

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await open_other_menu(_msg_update(_FREE_UID, btn("other", "ru"), cap), ctx)
    other_sent = next(
        m
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "menu_other:follow_monitor"
            for row in m.inline_keyboard
            for b in row
        )
    )
    assert len(other_sent.inline_keyboard[0]) == 2
    assert len(other_sent.inline_keyboard[3]) == 1
    assert other_sent.inline_keyboard[3][0].callback_data == (
        "menu_other:follow_monitor"
    )
    assert len(other_sent.inline_keyboard[4]) == 1
    assert other_sent.inline_keyboard[4][0].callback_data == "menu_other:watch"
    cap.assert_turn("menu_fullwidth_other")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await open_settings_menu(
        _msg_update(_FREE_UID, btn("settings", "ru"), cap), ctx
    )
    settings_sent = next(
        m
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "menu_settings:sys_notifications"
            for row in m.inline_keyboard
            for b in row
        )
    )
    sys_row = next(
        row
        for row in settings_sent.inline_keyboard
        if any(
            (b.callback_data or "") == "menu_settings:sys_notifications"
            for b in row
        )
    )
    assert len(sys_row) == 1
    cap.assert_turn("menu_fullwidth_settings")


async def _scenario_wizard_alert_type_other(db) -> None:
    """§2.1 Other — inline Other features; Back returns to alert type."""
    from handlers.wizard import _wz, alert_type_open_other, receive_new_sub_other

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "alert_type:other", cap)
    update.effective_message = query.message
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    state = await alert_type_open_other(update, ctx)
    assert state == _wz()["ALERT_TYPE"]
    labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert btn("watch", "ru") in labels
    assert btn("create_schedule", "ru") in labels
    assert btn("follow_monitor", "ru") in labels
    assert btn("whisper_alerts", "ru") in labels
    assert btn("chat", "ru") in labels
    assert btn("game_info", "ru") in labels
    assert btn("channel_stats", "ru") in labels
    assert btn("wizard_back", "ru") in labels
    assert btn("wizard_cancel", "ru") not in labels
    other_kb = next(
        m
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "new_sub_other:follow_monitor"
            for row in m.inline_keyboard
            for b in row
        )
    )
    assert len(other_kb.inline_keyboard[3]) == 1
    assert other_kb.inline_keyboard[3][0].callback_data == (
        "new_sub_other:follow_monitor"
    )
    assert len(other_kb.inline_keyboard[4]) == 1
    assert other_kb.inline_keyboard[4][0].callback_data == "new_sub_other:watch"
    cap.assert_turn("wizard_alert_type_other")

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "new_sub_other:back", cap)
    update.effective_message = query.message
    state = await receive_new_sub_other(update, ctx)
    assert state == _wz()["ALERT_TYPE"]
    back_labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert btn("other", "ru") in back_labels
    assert btn("wizard_cancel", "ru") in back_labels
    cap.assert_turn("wizard_alert_type_other_back")
    assert markup_has_escape_hatch(new_sub_other_keyboard("ru"))
    assert markup_has_escape_hatch(alert_type_keyboard("ru", show_drops=True))


async def _scenario_wizard_alert_type_picker(db) -> None:
    """§2.1 type picker — grouped hints, original labels, AI kept, Cancel."""
    from handlers.wizard import _go_alert_type_prompt, receive_new_sub_other

    def _callbacks(markups: list) -> list[str]:
        return [
            b.callback_data or ""
            for m in markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        ]

    expected_cbs = [
        "alert_type:live",
        "alert_type:end",
        "alert_type:upcoming",
        "alert_type:ai",
        "alert_type:category",
        "alert_type:drops",
        "alert_type:game",
        "alert_type:release",
        "alert_type:giveaways",
        "alert_type:other",
        "alert_type:cancel",
    ]
    expected_ru_labels = [
        t("alert_type_live", "ru"),
        t("alert_type_end", "ru"),
        t("alert_type_upcoming", "ru"),
        t("alert_type_ai", "ru"),
        t("alert_type_category", "ru"),
        t("alert_type_drops", "ru"),
        t("alert_type_game", "ru"),
        t("alert_type_release", "ru"),
        t("alert_type_giveaways", "ru"),
        btn("other", "ru"),
        btn("wizard_cancel", "ru"),
    ]

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("new", "ru"), cap)
    ctx = _ctx(application)
    await _go_alert_type_prompt(update, ctx, "ru")
    cbs = _callbacks(cap.markups)
    assert cbs == expected_cbs, cbs
    assert "alert_type:ai" in cbs
    assert "alert_type:faceit" not in cbs
    assert not any(cb.startswith("fc:") for cb in cbs)
    reply = update.effective_message.reply_text.await_args
    assert reply is not None
    type_text = str(reply.args[0] if reply.args else reply.kwargs.get("text") or "")
    assert type_text == t("alert_type_prompt", "ru"), type_text
    assert "Стрим начался / закончился / скоро начнётся" in type_text
    assert "Сменилась игра / Новые Drops / Новые стримы интересных игр" in type_text
    assert "Выход игры / Раздачи" in type_text
    picker = next(
        m
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "alert_type:live"
            for row in m.inline_keyboard
            for b in row
        )
    )
    assert [row[0].text for row in picker.inline_keyboard] == expected_ru_labels
    assert markup_has_escape_hatch(picker)
    cap.assert_turn("wizard_alert_type_picker")
    for loc in SUPPORTED_LOCALES:
        kb = alert_type_keyboard(
            loc, show_drops=True, show_release=True, show_giveaways=True
        )
        loc_cbs = [
            b.callback_data or ""
            for row in kb.inline_keyboard
            for b in row
        ]
        assert loc_cbs == expected_cbs, (loc, loc_cbs)
        assert "alert_type:faceit" not in loc_cbs
        assert markup_has_escape_hatch(kb)
        loc_prompt = t("alert_type_prompt", loc)
        assert loc_prompt.count("\n\n") == 3, loc_prompt

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "new_sub_other:back", cap)
    update.effective_message = query.message
    await receive_new_sub_other(update, ctx)
    back_cbs = _callbacks(cap.markups)
    assert back_cbs == expected_cbs, back_cbs
    assert "alert_type:faceit" not in back_cbs
    cap.assert_turn("wizard_alert_type_picker_back")


async def _scenario_wizard_ai_subscription(db) -> None:
    """§2.1c Create with AI — prompt / reject / need login / clips / confirm keep Cancel·Back."""
    from ai_subscription_intent import IntentNeedLogin, IntentReject, SubscriptionIntent
    from bot import AI_SUB_CONFIRM, AI_SUB_PROMPT
    from handlers.ai_subscription import (
        ai_sub_confirm_keyboard,
        receive_ai_subscription_callback,
        receive_ai_subscription_text,
        start_ai_subscription,
    )
    from handlers.wizard import _wz, wizard_back

    kb = alert_type_keyboard("ru", show_drops=True)
    callbacks = [
        b.callback_data
        for row in kb.inline_keyboard
        for b in row
    ]
    assert "alert_type:ai" in callbacks
    assert callbacks.index("alert_type:live") < callbacks.index("alert_type:end")
    assert callbacks.index("alert_type:end") < callbacks.index("alert_type:upcoming")
    assert callbacks.index("alert_type:upcoming") < callbacks.index("alert_type:ai")
    assert callbacks.index("alert_type:ai") < callbacks.index("alert_type:category")
    assert markup_has_escape_hatch(kb)
    assert markup_has_escape_hatch(ai_sub_confirm_keyboard("ru"))

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    update, query = _cb_update(_FREE_UID, "alert_type:ai", cap)
    update.effective_message = query.message
    ctx = _ctx(application)
    with patch(
        "handlers.ai_subscription.groq_api_ready", return_value=True
    ):
        state = await start_ai_subscription(update, ctx)
    assert state == AI_SUB_PROMPT
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "wizard_nav:cancel"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("wizard_ai_sub_prompt")

    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "расскажи анекдот", cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    with patch(
        "handlers.ai_subscription.extract_subscription_intent",
        return_value=IntentReject("not_subscription"),
    ):
        state = await receive_ai_subscription_text(update, ctx)
    assert state == AI_SUB_PROMPT
    cap.assert_turn("wizard_ai_sub_reject")

    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "Нарезку интересных моментов", cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    with patch(
        "handlers.ai_subscription.extract_subscription_intent",
        return_value=IntentReject("ai_clips"),
    ):
        state = await receive_ai_subscription_text(update, ctx)
    assert state == AI_SUB_PROMPT
    clips_sent = "\n".join(
        str(call.args[0] if call.args else call.kwargs.get("text") or "")
        for call in update.effective_message.reply_text.await_args_list
    )
    assert t("ai_sub_ai_clips", "ru") in clips_sent, clips_sent
    cap.assert_turn("wizard_ai_sub_clips")

    cap = _BotCapture()
    cap.wrap(bot)
    cover_prompt = (
        "С аватаром профиля твич и шаблон 🔴<ник> ведёт трансляцию"
    )
    update = _msg_update(_FREE_UID, cover_prompt, cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    with patch(
        "handlers.ai_subscription.extract_subscription_intent",
        return_value=IntentNeedLogin(
            alert_type="live",
            dest="dm",
            message_template="🔴{username} ведёт трансляцию",
            cover_requested=True,
            prompt_text=cover_prompt,
        ),
    ):
        state = await receive_ai_subscription_text(update, ctx)
    assert state == AI_SUB_PROMPT
    pending = ctx.user_data.get("ai_sub_pending") or {}
    assert pending.get("message_template") == "🔴{username} ведёт трансляцию"
    assert pending.get("cover_requested") is True
    blob = "\n".join(
        str(call.args[0] if call.args else call.kwargs.get("text") or "")
        for call in update.effective_message.reply_text.await_args_list
    )
    assert t("ai_sub_need_login", "ru") in blob, blob
    assert t("ai_sub_cover_upload_hint", "ru") in blob, blob
    cap.assert_turn("wizard_ai_sub_need_login")

    twitch = application.bot_data["twitch"]
    twitch.parse_username = MagicMock(return_value="okiaura")
    twitch.get_user = MagicMock(
        return_value={
            "id": "77",
            "login": "okiaura",
            "display_name": "okiaura",
        }
    )
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "okiaura", cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    with patch(
        "handlers.ai_subscription.extract_subscription_intent",
        return_value=IntentNeedLogin(prompt_text=cover_prompt),
    ), patch(
        "handlers.ai_subscription.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        state = await receive_ai_subscription_text(update, ctx)
    assert state == AI_SUB_CONFIRM
    assert not ctx.user_data.get("ai_sub_pending")
    intent = ctx.user_data.get("ai_sub_intent") or {}
    assert intent.get("twitch_login") == "okiaura"
    assert intent.get("message_template") == "🔴{username} ведёт трансляцию"
    blob = "\n".join(
        str(call.args[0] if call.args else call.kwargs.get("text") or "")
        for call in update.effective_message.reply_text.await_args_list
    )
    assert t("ai_sub_cover_upload_hint", "ru") in blob, blob
    assert "🔴{username} ведёт трансляцию" in blob, blob
    cap.assert_turn("wizard_ai_sub_login_followup")

    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("wizard_back", "ru"), cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    state = await wizard_back(update, ctx)
    assert state == AI_SUB_PROMPT
    cap.assert_turn("wizard_ai_sub_followup_back")

    twitch = application.bot_data["twitch"]
    twitch.parse_username = MagicMock(return_value="xqcow")
    twitch.get_user = MagicMock(
        return_value={
            "id": "123",
            "login": "xqcow",
            "display_name": "xQcOW",
        }
    )
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(
        _FREE_UID, "алерт когда xQc в эфире, в личку", cap
    )
    ctx = _ctx(application, user_data=ctx.user_data)
    with patch(
        "handlers.ai_subscription.extract_subscription_intent",
        return_value=SubscriptionIntent(
            alert_type="live",
            twitch_login="xqcow",
            dest="dm",
            message_template=None,
            advanced_requested=[],
        ),
    ), patch(
        "handlers.ai_subscription.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        state = await receive_ai_subscription_text(update, ctx)
    assert state == AI_SUB_CONFIRM
    assert ctx.user_data.get("wizard_back_state") == AI_SUB_CONFIRM
    cap.assert_turn("wizard_ai_sub_confirm")

    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("wizard_back", "ru"), cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    state = await wizard_back(update, ctx)
    assert state == AI_SUB_PROMPT
    cap.assert_turn("wizard_ai_sub_confirm_back")

    # Re-open confirm path for retry callback.
    twitch.parse_username = MagicMock(return_value="xqcow")
    twitch.get_user = MagicMock(
        return_value={
            "id": "123",
            "login": "xqcow",
            "display_name": "xQcOW",
        }
    )
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "xQc live DM", cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    with patch(
        "handlers.ai_subscription.extract_subscription_intent",
        return_value=SubscriptionIntent(
            alert_type="live",
            twitch_login="xqcow",
            dest="dm",
            message_template=None,
            advanced_requested=[],
        ),
    ), patch(
        "handlers.ai_subscription.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        state = await receive_ai_subscription_text(update, ctx)
    assert state == AI_SUB_CONFIRM

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "ai_sub:retry", cap)
    update.effective_message = query.message
    state = await receive_ai_subscription_callback(update, ctx)
    assert state == AI_SUB_PROMPT
    assert ctx.user_data.get("ai_sub_editing_description") is True
    assert ctx.user_data.get("ai_sub_intent")
    cap.assert_turn("wizard_ai_sub_retry")

    # Back from prompt after «Edit description» → restore confirm card.
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("wizard_back", "ru"), cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    state = await wizard_back(update, ctx)
    assert state == AI_SUB_CONFIRM
    assert ctx.user_data.get("ai_sub_editing_description") is None
    assert any(
        (b.callback_data or "") == "ai_sub:confirm"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("wizard_ai_sub_retry_back_confirm")

    # Back from confirm abandons draft → prompt; further Back → alert type.
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("wizard_back", "ru"), cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    state = await wizard_back(update, ctx)
    assert state == AI_SUB_PROMPT
    assert not ctx.user_data.get("ai_sub_intent")
    cap.assert_turn("wizard_ai_sub_confirm_back_abandon")

    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("wizard_back", "ru"), cap)
    ctx = _ctx(application, user_data=ctx.user_data)
    state = await wizard_back(update, ctx)
    assert state == _wz()["ALERT_TYPE"]
    assert any(
        (b.callback_data or "") == "alert_type:ai"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("wizard_ai_sub_prompt_back")


async def _scenario_stream_chat_webapp_and_menu_commands(db) -> None:
    """§1.4 Chat WebApp (Other + New→Other) and private Menu Button commands."""
    from handlers.settings import (
        _private_bot_commands,
        open_other_menu,
        open_stream_chat,
    )
    from handlers.wizard import _wz, alert_type_open_other, start_new_subscription

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    with patch("chat_webapp.PUBLIC_BASE_URL", "https://example.com"), patch(
        "chat_webapp.TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_FOR_SELF_CHECK"
    ):
        from i18n import other_menu_inline

        other = other_menu_inline("ru", user_id=_FREE_UID)
        assert markup_has_escape_hatch(other)
        other_chat = next(
            b
            for row in other.inline_keyboard
            for b in row
            if b.text == btn("chat", "ru")
        )
        assert other_chat.web_app is not None
        assert "t=" in other_chat.web_app.url

        new_other = new_sub_other_keyboard("ru", user_id=_FREE_UID)
        assert markup_has_escape_hatch(new_other)
        new_chat = next(
            b
            for row in new_other.inline_keyboard
            for b in row
            if b.text == btn("chat", "ru")
        )
        assert new_chat.web_app is not None
        assert new_chat.callback_data is None
        assert "t=" in new_chat.web_app.url

        application, bot = _app(db)
        cap = _BotCapture()
        cap.wrap(bot)
        update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
        ctx = _ctx(application)
        await open_other_menu(update, ctx)
        assert any(
            getattr(m, "inline_keyboard", None)
            and any(
                getattr(b, "web_app", None)
                and "t=" in (b.web_app.url or "")
                for row in m.inline_keyboard
                for b in row
            )
            for m in cap.markups
        )
        # Other is an inline panel; pulse may refresh main_menu (Android sticky).
        _assert_no_submenu_sticky(cap.markups, user_id=_FREE_UID)
        cap.assert_turn("other_menu_chat_webapp")

        application, bot = _app(db)
        cap = _BotCapture()
        cap.wrap(bot)
        update, query = _cb_update(_FREE_UID, "alert_type:other", cap)
        update.effective_message = query.message
        ctx = _ctx(application)
        state = await alert_type_open_other(update, ctx)
        assert state == _wz()["ALERT_TYPE"]
        opened = next(
            b
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
            if b.text == btn("chat", "ru")
        )
        assert opened.web_app is not None
        assert "t=" in opened.web_app.url
        cap.assert_turn("wizard_other_chat_webapp")

        from telegram.constants import ChatType

        application, bot = _app(db)
        cap = _BotCapture()
        cap.wrap(bot)
        update = _msg_update(_FREE_UID, "/chat", cap)
        update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
        ctx = _ctx(application)
        with patch(
            "handlers.settings.sync_stream_chat_menu_button",
            new=AsyncMock(),
        ), patch(
            "handlers.settings.beta_features.is_enabled",
            return_value=True,
        ):
            await open_stream_chat(update, ctx)
        assert any(
            getattr(m, "inline_keyboard", None)
            and any(
                getattr(b, "web_app", None) for row in m.inline_keyboard for b in row
            )
            for m in cap.markups
        )
        # /chat should not also re-push the Other reply keyboard.
        assert not any(getattr(m, "keyboard", None) for m in cap.markups)
        cap.assert_turn("cmd_chat_inline_webapp")

        application, bot = _app(db)
        cap = _BotCapture()
        cap.wrap(bot)
        update = _msg_update(_FREE_UID, "/etc", cap)
        ctx = _ctx(application)
        await open_other_menu(update, ctx)
        cap.assert_turn("cmd_etc_other_menu")

        application, bot = _app(db)
        cap = _BotCapture()
        cap.wrap(bot)
        update = _msg_update(_FREE_UID, "/other", cap)
        ctx = _ctx(application)
        await open_other_menu(update, ctx)
        cap.assert_turn("cmd_other_other_menu")

        # Fresh owner: earlier wizard scenarios may leave unfinished drafts on _FREE_UID.
        new_uid = _FREE_UID + 901
        db.upsert_user(new_uid)
        db.set_user_locale(new_uid, "ru")
        application, bot = _app(db)
        cap = _BotCapture()
        cap.wrap(bot)
        update = _msg_update(new_uid, "/new", cap)
        ctx = _ctx(application)
        with patch("handlers.wizard.analytics.capture"):
            state = await start_new_subscription(update, ctx)
        assert state == _wz()["ALERT_TYPE"]
        cap.assert_turn("cmd_new_alert_type")

    from handlers.settings import _admin_private_bot_commands

    cmds = [c.command for c in _private_bot_commands("ru")]
    assert cmds == [
        "start",
        "new",
        "import",
        "list",
        "history",
        "other",
        "settings",
        "help",
    ]
    assert "admin" not in cmds
    admin_cmds = [c.command for c in _admin_private_bot_commands("ru")]
    assert admin_cmds[-1] == "admin"
    assert admin_cmds[:-1] == cmds
    # Descriptions match reply-keyboard labels (without leading emoji).
    by_cmd = {c.command: c.description for c in _private_bot_commands("ru")}
    assert by_cmd["new"] in btn("new", "ru")
    assert by_cmd["import"] in btn("import_twitch", "ru")
    assert by_cmd["list"] in btn("list", "ru")
    assert by_cmd["history"] in btn("alert_history", "ru")
    assert by_cmd["other"] in btn("other", "ru")
    assert by_cmd["settings"] in btn("settings", "ru")
    assert by_cmd["help"] in btn("feedback", "ru")
    assert t("cmd_admin_desc", "ru") in btn("admin", "ru")


async def _scenario_other_game_info(db) -> None:
    """§1.4 Other → Game info — search Cancel; pick card pulses menu (no lasting menu_main)."""
    from handlers.game_info import (
        cancel_game_info_callback,
        receive_game_info_pick,
        start_game_info,
        _wz,
    )
    from telegram.ext import ConversationHandler

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("game_info", "ru"), cap)
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)
    state = await start_game_info(update, ctx)
    assert state == _wz()["GAME_INFO_SEARCH"]
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "ginfo:cancel"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("other_game_info_search")

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "ginfo:cancel", cap)
    update.effective_message = query.message
    state = await cancel_game_info_callback(update, ctx)
    assert state == ConversationHandler.END
    cap.assert_turn("other_game_info_cancel")

    # Card pick (released): «Find streams»; pulse restores reply keyboard.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, query = _cb_update(_FREE_UID, "ginfo:pick:42", cap)

    async def _pulse(*_a, **_k):
        cap.note_pulse()

    with (
        patch("handlers.game_info._send_game_card", new=AsyncMock()) as send_card,
        patch("handlers.game_info._pulse_reply_keyboard", new=_pulse),
        patch(
            "handlers.game_info.load_game_release_dates",
            new=AsyncMock(return_value=[{"date": 1}]),
        ),
        patch.object(
            db,
            "igdb_game_by_id",
            return_value={"id": 42, "name": "Half-Life", "summary": "x"},
        ),
    ):
        state = await receive_game_info_pick(update, ctx)
    assert state == ConversationHandler.END
    send_card.assert_awaited()
    released_markup = send_card.await_args.kwargs.get("reply_markup")
    assert released_markup is not None
    released_cbs = [
        b.callback_data or ""
        for row in released_markup.inline_keyboard
        for b in row
    ]
    assert "rel:streams:42" in released_cbs
    assert not any(cb.startswith("ginfo:remind:") for cb in released_cbs)
    menu = t("menu_main", "ru")
    for call in bot.send_message.await_args_list:
        text = call.kwargs.get("text")
        if text is None and len(call.args) > 1:
            text = call.args[1]
        assert text != menu, f"unexpected lasting menu_main: {text!r}"
    cap.assert_turn("other_game_info_card")

    # Upcoming release: «Remind about release» instead of find-streams.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, query = _cb_update(_FREE_UID, "ginfo:pick:99", cap)
    future_ts = 4102444800  # 2100-01-01 UTC
    with (
        patch("handlers.game_info._send_game_card", new=AsyncMock()) as send_card,
        patch("handlers.game_info._pulse_reply_keyboard", new=_pulse),
        patch(
            "handlers.game_info.load_game_release_dates",
            new=AsyncMock(return_value=[{"date": future_ts}]),
        ),
        patch.object(
            db,
            "igdb_game_by_id",
            return_value={"id": 99, "name": "Future", "summary": "y"},
        ),
    ):
        state = await receive_game_info_pick(update, ctx)
    assert state == ConversationHandler.END
    upcoming_markup = send_card.await_args.kwargs.get("reply_markup")
    assert upcoming_markup is not None
    upcoming_cbs = [
        b.callback_data or ""
        for row in upcoming_markup.inline_keyboard
        for b in row
    ]
    assert "ginfo:remind:99" in upcoming_cbs
    assert "rel:streams:99" not in upcoming_cbs
    cap.assert_turn("other_game_info_card_upcoming")

    # Unknown release date: same remind button (release wizard TBA path).
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, query = _cb_update(_FREE_UID, "ginfo:pick:77", cap)
    with (
        patch("handlers.game_info._send_game_card", new=AsyncMock()) as send_card,
        patch("handlers.game_info._pulse_reply_keyboard", new=_pulse),
        patch(
            "handlers.game_info.load_game_release_dates",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(
            db,
            "igdb_game_by_id",
            return_value={
                "id": 77,
                "name": "TBA",
                "summary": "z",
                "first_release_date": None,
            },
        ),
    ):
        state = await receive_game_info_pick(update, ctx)
    assert state == ConversationHandler.END
    unknown_markup = send_card.await_args.kwargs.get("reply_markup")
    assert unknown_markup is not None
    unknown_cbs = [
        b.callback_data or ""
        for row in unknown_markup.inline_keyboard
        for b in row
    ]
    assert "ginfo:remind:77" in unknown_cbs
    assert "rel:streams:77" not in unknown_cbs
    cap.assert_turn("other_game_info_card_unknown_date")


async def _scenario_other_channel_stats(db) -> None:
    """§1.4 Other → Channel stats: button order; upsell without Premium; OAuth when entitled."""
    from handlers.channel_stats import start_channel_stats

    other_labels = [b.text for row in other_menu("ru").keyboard for b in row]
    assert btn("channel_stats", "ru") in other_labels
    gi = other_labels.index(btn("game_info", "ru"))
    assert gi < other_labels.index(btn("follow_monitor", "ru"))
    assert gi < other_labels.index(btn("watch", "ru"))
    assert gi < other_labels.index(btn("channel_stats", "ru"))
    assert markup_has_escape_hatch(other_menu("ru"))
    assert markup_has_escape_hatch(new_sub_other_keyboard("ru"))
    assert any(
        (b.callback_data or "") == "new_sub_other:channel_stats"
        for row in new_sub_other_keyboard("ru").inline_keyboard
        for b in row
    )

    db.upsert_user(_FREE_UID)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("channel_stats", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.channel_stats.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch(
        "premium_handlers.open_premium_intent_screen",
        new=AsyncMock(),
    ) as prem_intent:
        await start_channel_stats(update, ctx)
        prem_intent.assert_awaited()
        assert prem_intent.await_args.kwargs.get("feature") == "channel_stats"
        assert prem_intent.await_args.kwargs.get("source") == "channel_stats"

    application, bot = _app(db)
    twitch = application.bot_data["twitch"]
    twitch.build_authorize_url = MagicMock(
        return_value="https://id.twitch.tv/oauth2/authorize?x=1"
    )
    sent: list[tuple] = []

    async def _capture_send(*args, **kwargs):
        sent.append((args, kwargs))
        return SimpleNamespace(message_id=len(sent) + 1, chat_id=0)

    bot.send_message = AsyncMock(side_effect=_capture_send)
    update = _msg_update(_FREE_UID, btn("channel_stats", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.channel_stats.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.channel_stats._oauth_ready",
        return_value=True,
    ), patch(
        "config.twitch_oauth_redirect_uri",
        return_value="https://example.test/oauth",
    ), patch(
        "health.create_pending_login_state",
        return_value="cs-state",
    ):
        await start_channel_stats(update, ctx)
    assert sent
    blobs = []
    oauth_markups = []
    for args, kwargs in sent:
        if len(args) >= 2:
            blobs.append(str(args[1]))
        blobs.append(str(kwargs.get("text") or ""))
        rm = kwargs.get("reply_markup")
        if rm is not None:
            oauth_markups.append(rm)
    blob = " ".join(blobs).lower()
    assert "twitch" in blob or "подтверд" in blob
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            urlparse(b.url or "").hostname == "id.twitch.tv"
            for row in m.inline_keyboard
            for b in row
        )
        for m in oauth_markups
    )


async def _scenario_other_audio_watch(db) -> None:
    """§1.4 Other → Audio watch: setup Back; 1 min delay; delete alerts after stream."""
    from handlers.audio_watch import on_audio_watch_callback, open_audio_watch
    from handlers.settings import open_other_menu
    from i18n import other_menu_inline

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    shown = other_menu("ru", user_id=_FREE_UID, db=db)
    labels = [b.text for row in shown.keyboard for b in row]
    assert btn("audio_watch", "ru") in labels
    assert markup_has_escape_hatch(shown)
    assert any(
        (b.callback_data or "") == "menu_other:audio_watch"
        for row in other_menu_inline(
            "ru", user_id=_FREE_UID, db=db
        ).inline_keyboard
        for b in row
    )
    assert any(
        (b.callback_data or "") == "new_sub_other:audio_watch"
        for row in new_sub_other_keyboard(
            "ru", user_id=_FREE_UID, db=db
        ).inline_keyboard
        for b in row
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    await open_other_menu(_msg_update(_FREE_UID, btn("other", "ru"), cap), ctx)
    assert any(
        (b.callback_data or "") == "menu_other:audio_watch"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("other_audio_watch_menu")

    cap = _BotCapture()
    cap.wrap(bot)
    await open_audio_watch(
        _msg_update(_FREE_UID, btn("audio_watch", "ru"), cap), ctx
    )
    assert any(
        (b.callback_data or "") == "audio_watch:back"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    assert any(
        (b.url or "").endswith("/download/audio-watch-agent.zip")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    setup_text = "\n".join(cap.texts)
    assert "около минуты" in setup_text
    assert "удаляются" in setup_text
    cap.assert_turn("other_audio_watch_setup")

    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "audio_watch:toggle", cap)
    await on_audio_watch_callback(update, ctx)
    cap.assert_turn("other_audio_watch_toggle")
    assert not any(
        (b.callback_data or "") in ("audio_watch:dest", "audio_watch:chat_oauth")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )

    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "audio_watch:rotate", cap)
    await on_audio_watch_callback(update, ctx)
    cap.assert_turn("other_audio_watch_rotate")

    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, "audio_watch:back", cap)
    await on_audio_watch_callback(update, ctx)
    cap.assert_turn("other_audio_watch_back")


async def _scenario_wizard_extras_checkboxes(db) -> None:
    """§2 / §2.12 Extras delete → finish (no fail-notify step); delay/repeat/pin unchanged."""
    from handlers.wizard import (
        _go_delay_prompt,
        _prompt_delete_old,
        _prompt_repeat_step,
        receive_advanced_options_next,
        receive_delete_old,
        receive_wizard_delete_age_minutes,
        receive_wizard_pin_unpin_minutes,
        _wz,
    )
    from telegram.ext import ConversationHandler

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    # Prior wizard Reply stays visible in real UX (dest step).
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "advanced_options_done": True,
            "adv_want_delete": True,
            "twitch_username": "streamer",
            "twitch_user_id": "100",
            "alert_type": "live",
            "dest_type": "channel",
            "pending_chat_id": -1001,
            "pending_thread_id": None,
            "message_template": "hi",
        }
    )
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await _prompt_delete_old(update, ctx, "ru")

    # Delete enabled → minutes prompt first, sub is created after the answer.
    assert state == _wz()["DELETE_AGE_MINUTES"]
    assert not any(
        s.twitch_username == "streamer"
        for s in db.get_subscriptions_by_owner(_FREE_UID)
    )
    update = _msg_update(_FREE_UID, "60", cap)
    state = await receive_wizard_delete_age_minutes(update, ctx)
    assert state == ConversationHandler.END
    created = [
        s
        for s in db.get_subscriptions_by_owner(_FREE_UID)
        if s.twitch_username == "streamer"
    ]
    assert created and created[-1].delete_previous is True
    assert created[-1].notify_delete_fail is True
    assert created[-1].delete_previous_after_minutes == 60
    inline_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert not any(cb.startswith("delete_old:") for cb in inline_cbs)
    assert not any(cb.startswith("delete_fail:") for cb in inline_cbs)
    cap.assert_turn("wizard_delete_from_extras")

    # §2.12 legacy Yes → finish without delete_fail UI.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update, _query = _cb_update(_FREE_UID, "delete_old:1", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "twitch_username": "legacy",
            "twitch_user_id": "101",
            "alert_type": "live",
            "dest_type": "channel",
            "pending_chat_id": -1002,
            "pending_thread_id": None,
            "message_template": "hi",
        }
    )
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_delete_old(update, ctx)
    assert state == _wz()["DELETE_AGE_MINUTES"]
    update = _msg_update(_FREE_UID, "0", cap)
    state = await receive_wizard_delete_age_minutes(update, ctx)
    assert state == ConversationHandler.END
    legacy = [
        s
        for s in db.get_subscriptions_by_owner(_FREE_UID)
        if s.twitch_username == "legacy"
    ]
    assert legacy and legacy[-1].notify_delete_fail is True
    assert legacy[-1].delete_previous_after_minutes == 0
    assert not any(
        (b.callback_data or "").startswith("delete_fail:")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("wizard_delete_old_yes_no_fail_step")

    # Pin enabled → pin-unpin minutes prompt; "-1" = unpin at stream end.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "-1", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "pin_message": True,
            "twitch_username": "pinned",
            "twitch_user_id": "102",
            "alert_type": "live",
            "dest_type": "channel",
            "pending_chat_id": -1003,
            "pending_thread_id": None,
            "message_template": "hi",
        }
    )
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_wizard_pin_unpin_minutes(update, ctx)
    assert state == ConversationHandler.END
    pinned = [
        s
        for s in db.get_subscriptions_by_owner(_FREE_UID)
        if s.twitch_username == "pinned"
    ]
    assert pinned and pinned[-1].pin_message is True
    assert pinned[-1].pin_unpin_after_minutes == -1

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "advanced_options_done": True,
            "adv_want_delay": True,
            "twitch_username": "streamer",
            "alert_type": "live",
        }
    )
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await _go_delay_prompt(update, ctx, "ru")
    assert state == _wz()["DELAY_MINUTES"]
    assert not any(
        (b.callback_data or "").startswith("delay_send:")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("wizard_delay_from_extras")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "advanced_options_done": True,
            "adv_want_repeat": True,
            "twitch_username": "streamer",
            "alert_type": "live",
        }
    )
    with patch(
        "handlers.wizard.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await _prompt_repeat_step(update, ctx, "ru")
    assert state == _wz()["REPEAT_MUTE_MINUTES"]
    assert not any(
        (b.callback_data or "").startswith("repeat:")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )
    cap.assert_turn("wizard_repeat_from_extras")
    assert ConversationHandler.END != state

    # §2.5 pin — Extras checkbox sets pin_message without a second Yes/No.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update, _query = _cb_update(_FREE_UID, "advopt:next", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "adv_want_pin": True,
            "adv_want_image": False,
            "adv_want_strip": False,
            "adv_want_ignore": False,
            "adv_want_delay": False,
            "adv_want_repeat": False,
            "adv_want_delete": False,
            "adv_want_buttons": False,
            "adv_want_chat": False,
            "message_template": "hi",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard._go_ignore_keywords_prompt",
        new=AsyncMock(return_value=_wz()["IGNORE_KEYWORDS"]),
    ):
        state = await receive_advanced_options_next(update, ctx)
    assert ctx.user_data.get("pin_message") is True
    assert ctx.user_data.get("advanced_options_done") is True
    cap.assert_turn("wizard_pin_from_extras")
    assert state == _wz()["IGNORE_KEYWORDS"]


async def _scenario_wizard_repeats_overlap(db) -> None:
    """§2 Extras — repeats + overlap (live/beta): dedicated overlap screen; CSV repeats."""
    from handlers.wizard import (
        _go_advanced_options_prompt,
        _go_after_image_step,
        _go_after_repeat,
        receive_advanced_options_next,
        receive_advanced_options_toggle,
        receive_overlap_options,
        receive_repeats_minutes,
        _wz,
    )
    from i18n import t

    # End alert: no repeats/overlap rows.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "bye",
            "alert_type": "end",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    end_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:repeats" not in end_cbs
    assert "advopt:toggle:overlap" not in end_cbs
    cap.assert_turn("wizard_repeats_overlap_hidden_on_end")

    # Live + beta: master rows only (no nested Extras checkboxes).
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "hi https://twitch.tv/x",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    live_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:section:advanced" in live_cbs
    assert "advopt:toggle:repeats" not in live_cbs  # collapsed under section
    assert "advopt:toggle:overlap" not in live_cbs
    from handlers.wizard import receive_advanced_options_section

    update, _query = _cb_update(_FREE_UID, "advopt:section:advanced", cap)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await receive_advanced_options_section(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    assert ctx.user_data.get("advopt_advanced_expanded") is True
    live_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:repeats" in live_cbs
    assert "advopt:toggle:overlap" in live_cbs
    assert "advopt:toggle:overlap_block" not in live_cbs
    assert "advopt:toggle:overlap_block_repeats" not in live_cbs
    cap.assert_turn("wizard_repeats_overlap_shown_on_live")

    update, _query = _cb_update(_FREE_UID, "advopt:toggle:overlap", cap)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await receive_advanced_options_toggle(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    assert ctx.user_data.get("adv_want_overlap") is True
    assert ctx.user_data.get("adv_want_overlap_block") is False
    assert ctx.user_data.get("adv_want_overlap_block_repeats") is False
    after_overlap = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:overlap_block" not in after_overlap
    assert "advopt:toggle:overlap_block_repeats" not in after_overlap
    cap.note_pulse()
    cap.assert_turn("wizard_overlap_master_defaults_off")

    update, _query = _cb_update(_FREE_UID, "advopt:toggle:repeats", cap)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await receive_advanced_options_toggle(update, ctx)
    assert ctx.user_data.get("adv_want_repeats") is True
    cap.note_pulse()
    cap.assert_turn("wizard_repeats_toggled")

    update, _query = _cb_update(_FREE_UID, "advopt:next", cap)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.wizard._go_after_image_step",
        new=AsyncMock(return_value=_wz()["OVERLAP_OPTIONS"]),
    ):
        state = await receive_advanced_options_next(update, ctx)
    assert state == _wz()["OVERLAP_OPTIONS"]
    assert ctx.user_data.get("block_overlap") is False
    assert ctx.user_data.get("block_repeat_when_last") is False
    assert ctx.user_data.get("adv_want_repeats") is True
    cap.note_pulse()
    cap.assert_turn("wizard_repeats_overlap_next_flags")

    # Dedicated overlap screen: description + two checkboxes (default off).
    update = _msg_update(_FREE_UID, "x", cap)
    with patch(
        "handlers.wizard._go_category_filter_prompt",
        new=AsyncMock(return_value=_wz()["CATEGORY_FILTER"]),
    ):
        state = await _go_after_image_step(update, ctx, "ru")
    assert state == _wz()["OVERLAP_OPTIONS"]
    overlap_texts = [
        str(c.args[1]) if len(c.args) > 1 else str(c.kwargs.get("text") or "")
        for c in bot.send_message.call_args_list
    ] + [
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.call_args_list
    ]
    assert any(
        "Защита от дублей" in t or "Overlap" in t for t in overlap_texts
    ), overlap_texts
    opt_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "overlap_opt:toggle:block" in opt_cbs
    assert "overlap_opt:toggle:block_repeats" in opt_cbs
    assert "overlap_opt:next" in opt_cbs
    assert ctx.user_data.get("adv_want_overlap_block") is False
    assert ctx.user_data.get("adv_want_overlap_block_repeats") is False
    # Inline-only screen; Reply Cancel from prior wizard step covers escape.
    cap.note_pulse()
    cap.assert_turn("wizard_overlap_options_screen")

    update, _query = _cb_update(_FREE_UID, "overlap_opt:toggle:block", cap)
    state = await receive_overlap_options(update, ctx)
    assert state == _wz()["OVERLAP_OPTIONS"]
    assert ctx.user_data.get("adv_want_overlap_block") is True
    update, _query = _cb_update(_FREE_UID, "overlap_opt:toggle:block_repeats", cap)
    state = await receive_overlap_options(update, ctx)
    assert ctx.user_data.get("adv_want_overlap_block_repeats") is True
    update, _query = _cb_update(_FREE_UID, "overlap_opt:next", cap)
    with patch(
        "handlers.wizard._go_category_filter_prompt",
        new=AsyncMock(return_value=_wz()["CATEGORY_FILTER"]),
    ):
        state = await receive_overlap_options(update, ctx)
    assert state == _wz()["CATEGORY_FILTER"]
    assert ctx.user_data.get("block_overlap") is True
    assert ctx.user_data.get("block_repeat_when_last") is True
    cap.note_pulse()
    cap.assert_turn("wizard_overlap_options_saved")

    # After restart-mute step → CSV prompt with function description.
    update = _msg_update(_FREE_UID, "x", cap)
    with patch("beta.is_enabled", return_value=True):
        state = await _go_after_repeat(update, ctx, "ru")
    assert state == _wz()["REPEATS_MINUTES"]
    repeats_texts = [
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.call_args_list
    ]
    prompt = t("repeats_minutes_prompt", "ru")
    assert any(prompt == txt or "Повтор каждые N мин" in txt for txt in repeats_texts), repeats_texts
    assert any("онлайн" in txt for txt in repeats_texts), repeats_texts
    cap.assert_turn("wizard_repeats_minutes_prompt")

    update = _msg_update(_FREE_UID, "5, 15, 30", cap)
    with patch(
        "handlers.wizard._go_after_repeats",
        new=AsyncMock(return_value=_wz()["DEST_TYPE"]),
    ):
        state = await receive_repeats_minutes(update, ctx)
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data.get("repeat_notify_minutes") == "5,15,30"
    cap.note_pulse()
    cap.assert_turn("wizard_repeats_minutes_saved")


async def _scenario_wizard_type_and_extras_copy(db) -> None:
    """§2.1/§2.5 — type picker groups types with short hints; type desc lands
    once on the first wizard step; Extras shows the generic advanced-settings
    text, no hints."""
    from handlers.wizard import (
        _go_advanced_options_prompt,
        _go_alert_type_prompt,
        receive_alert_type,
        receive_dest_type,
        _wz,
    )
    from i18n import t

    def _last_text(mock) -> str:
        call = mock.await_args
        assert call is not None
        args, kwargs = call.args, call.kwargs
        return str(args[0] if args else kwargs.get("text") or "")

    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "100", "login": "streamer", "display_name": "S"}
    twitch.is_twitch_url.return_value = False

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("new", "ru"), cap)
    ctx = _ctx(application)
    await _go_alert_type_prompt(update, ctx, "ru")
    type_text = _last_text(update.effective_message.reply_text)
    assert type_text == t("alert_type_prompt", "ru"), type_text
    assert "Стрим начался / закончился / скоро начнётся" in type_text
    assert "Сменилась игра / Новые Drops / Новые стримы интересных игр" in type_text
    assert "Выход игры / Раздачи" in type_text
    assert t("alert_type_desc_live", "ru") not in type_text
    cap.assert_turn("wizard_alert_type_intro_only")

    update, query = _cb_update(_FREE_UID, "alert_type:live", cap)
    cap.wrap(bot)
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        await receive_alert_type(update, ctx)
    first_step = _last_text(query.edit_message_text)
    assert t("alert_type_desc_live", "ru") in first_step, first_step
    assert ctx.user_data.get("alert_type_desc_shown") is True
    cap.note_pulse()
    cap.assert_turn("wizard_alert_type_desc_on_first_step")

    update, _query = _cb_update(_FREE_UID, "dest:skip", cap)
    cap.wrap(bot)
    await receive_dest_type(update, ctx)
    next_text = cap.texts[-1] if cap.texts else ""
    assert t("alert_type_desc_live", "ru") not in next_text, next_text
    cap.note_pulse()
    cap.assert_turn("wizard_alert_type_desc_shown_once")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "hi https://twitch.tv/x",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    extras_text = _last_text(update.effective_message.reply_text)
    from i18n import advanced_options_prompt_html

    assert extras_text == advanced_options_prompt_html("ru"), extras_text
    assert "Продвинутые настройки предлагают" in extras_text
    assert "Полное описание возможностей" in extras_text
    assert "•" not in extras_text
    cap.assert_turn("wizard_extras_generic_copy")


async def _scenario_end_alert_update_option(db) -> None:
    """§2.5 / §4 — end-alert «Обновление оповещения» and the advanced-settings link."""
    from handlers.subscriptions import edit_menu, on_edit_bool_menu, on_edit_pick
    from handlers.wizard import (
        _go_advanced_options_prompt,
        receive_advanced_options_section,
        receive_advanced_options_toggle,
        _wz,
    )
    from i18n import advanced_options_intro_html, advanced_options_prompt_html

    help_label = "Полное описание возможностей"
    intro = "Продвинутые настройки предлагают"

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "hi",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
        assert state == _wz()["ADVANCED_OPTIONS"]
        extras_text = str(update.effective_message.reply_text.await_args.args[0])
        assert extras_text == advanced_options_prompt_html("ru"), extras_text
        assert intro in extras_text and help_label in extras_text
        assert 'href="https://twitchbot.games/advanced?lang=ru"' in extras_text
        update, _query = _cb_update(_FREE_UID, "advopt:section:advanced", cap)
        state = await receive_advanced_options_section(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    assert "advopt:toggle:end_edit" not in _inline_callbacks(cap)
    cap.assert_turn("wizard_end_edit_hidden_on_live")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "bye",
            "alert_type": "end",
            "twitch_username": "streamer",
            "wizard_edit": True,
            "edit_sub_id": 1,
        }
    )
    with patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"), patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
        assert state == _wz()["ADVANCED_OPTIONS"]
        extras_text = str(update.effective_message.reply_text.await_args.args[0])
        assert extras_text == advanced_options_prompt_html("ru"), extras_text
        update, _query = _cb_update(_FREE_UID, "advopt:section:advanced", cap)
        state = await receive_advanced_options_section(update, ctx)
        assert state == _wz()["ADVANCED_OPTIONS"]
        labels = {
            (b.callback_data or ""): b.text
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        }
        assert labels["advopt:toggle:end_edit"].startswith("⬜️ ")
        update, _query = _cb_update(_FREE_UID, "advopt:toggle:end_edit", cap)
        state = await receive_advanced_options_toggle(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    assert ctx.user_data.get("adv_want_end_edit") is True
    cap.note_pulse()
    cap.assert_turn("wizard_end_edit_toggled_on_edit_wizard")

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="streamer_end_edit",
        twitch_user_id="102",
        message_template="ended",
        dest_type="channel",
        chat_id=-1003,
        thread_id=None,
        notify_on_live=False,
        notify_on_end=True,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    with patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"), patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_pick(update, ctx)
        edit_text = ""
        for call in bot.send_message.await_args_list:
            text = str(call.args[1] if len(call.args) > 1 else call.kwargs.get("text") or "")
            if intro in text:
                edit_text = text
        if not edit_text and query.edit_message_text.await_args:
            edit_text = str(
                query.edit_message_text.await_args.args[0]
                if query.edit_message_text.await_args.args
                else query.edit_message_text.await_args.kwargs.get("text") or ""
            )
        assert intro in edit_text, edit_text
        assert help_label in edit_text
        assert advanced_options_intro_html("ru") in edit_text
        edit_labels = {
            (b.callback_data or ""): b.text
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        }
        update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:when", cap)
        from handlers.subscriptions import on_edit_section

        await on_edit_section(update, ctx)
        edit_labels = {
            (b.callback_data or ""): b.text
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        }
        assert "выкл" in edit_labels[f"edit_f:{sub_id}:end_edit"]
        update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:end_edit", cap)
        with patch(
            "handlers.subscriptions.prem.has_feature",
            new=AsyncMock(return_value=True),
        ):
            await on_edit_bool_menu(update, ctx)
    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None and sub.end_edit_live_alert is True
    cap.assert_turn("subscriptions_edit_end_edit")


async def _scenario_wizard_collab_notify_mode(db) -> None:
    """§2 Extras — collab template → notify mode screen (exclusive checkboxes)."""
    from handlers.wizard import (
        receive_collab_notify_mode,
        receive_collab_template,
        _wz,
    )
    from i18n import t

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "collab {guest_login}", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "live {username}",
            "alert_type": "live",
            "twitch_username": "streamer",
            "adv_want_collab": True,
        }
    )
    state = await receive_collab_template(update, ctx)
    assert state == _wz()["COLLAB_NOTIFY_MODE"]
    assert ctx.user_data.get("notify_on_collab") is True
    assert ctx.user_data.get("collab_edit_previous") is False
    notify_texts = [
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.call_args_list
    ]
    assert any(
        t("collab_notify_mode_prompt", loc) in txt
        for loc in SUPPORTED_LOCALES
        for txt in notify_texts
    ), notify_texts
    opt_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "collab_notify:toggle:new" in opt_cbs
    assert "collab_notify:toggle:edit" in opt_cbs
    assert "collab_notify:next" in opt_cbs
    # Inline-only screen; Reply Cancel/Back from ConversationHandler covers escape.
    cap.note_pulse()
    cap.assert_turn("wizard_collab_notify_mode_screen")

    update, _query = _cb_update(_FREE_UID, "collab_notify:toggle:edit", cap)
    state = await receive_collab_notify_mode(update, ctx)
    assert state == _wz()["COLLAB_NOTIFY_MODE"]
    assert ctx.user_data.get("collab_edit_previous") is True
    update, _query = _cb_update(_FREE_UID, "collab_notify:toggle:new", cap)
    state = await receive_collab_notify_mode(update, ctx)
    assert ctx.user_data.get("collab_edit_previous") is False
    cap.note_pulse()
    cap.assert_turn("wizard_collab_notify_mode_exclusive")

    update, _query = _cb_update(_FREE_UID, "collab_notify:toggle:edit", cap)
    state = await receive_collab_notify_mode(update, ctx)
    assert ctx.user_data.get("collab_edit_previous") is True
    update, _query = _cb_update(_FREE_UID, "collab_notify:next", cap)
    with patch(
        "handlers.wizard._continue_after_collab_notify_mode",
        new=AsyncMock(return_value=_wz()["DEST_TYPE"]),
    ) as cont:
        state = await receive_collab_notify_mode(update, ctx)
    assert state == _wz()["DEST_TYPE"]
    assert ctx.user_data.get("collab_edit_previous") is True
    cont.assert_awaited()
    cap.note_pulse()
    cap.assert_turn("wizard_collab_notify_mode_next")


async def _scenario_wizard_top_donations(db) -> None:
    """§2 Extras — top donations (end alert): toggle, OAuth prompt, template step."""
    from handlers.wizard import (
        _go_advanced_options_prompt,
        receive_advanced_options_next,
        receive_advanced_options_toggle,
        receive_top_donations_template,
        _wz,
    )

    # Live alert: no top-donations row.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "bye",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    live_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:top_donations" not in live_cbs
    cap.assert_turn("wizard_top_donations_hidden_on_live")

    # End + beta: row visible; toggle on → OAuth link message; Next → template.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "stream ended",
            "alert_type": "end",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    end_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:top_donations" in end_cbs
    cap.assert_turn("wizard_top_donations_shown_on_end")

    update, _query = _cb_update(_FREE_UID, "advopt:toggle:top_donations", cap)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True), patch(
        "donationalerts.configured", return_value=True
    ), patch(
        "donationalerts.build_authorize_url",
        return_value="https://www.donationalerts.com/oauth/authorize?x=1",
    ), patch(
        "health.create_pending_login_state", return_value="da-state"
    ):
        state = await receive_advanced_options_toggle(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    assert ctx.user_data.get("adv_want_top_donations") is True
    oauth_texts = [
        str(c.kwargs.get("text") or (c.args[1] if len(c.args) > 1 else ""))
        for c in bot.send_message.await_args_list
    ]
    assert any("DonationAlerts" in t or "привяз" in t.lower() for t in oauth_texts) or any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.url or "").startswith("https://www.donationalerts.com/oauth/authorize")
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    # OAuth prompt is URL-button only (no Cancel) — escape hatch is wizard Reply
    # from the prior Extras screen still in the chat; pulse covers that.
    cap.note_pulse()
    cap.assert_turn("wizard_top_donations_oauth_prompt")

    update, _query = _cb_update(_FREE_UID, "advopt:next", cap)
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_advanced_options_next(update, ctx)
    assert state == _wz()["TOP_DONATIONS_TEMPLATE"]
    assert ctx.user_data.get("top_donations") is True
    cap.assert_turn("wizard_top_donations_template")

    update = _msg_update(_FREE_UID, "• {donate_user} — {donate_sum}", cap)
    with patch(
        "handlers.wizard._go_ignore_keywords_prompt",
        new=AsyncMock(return_value=_wz()["IGNORE_KEYWORDS"]),
    ):
        state = await receive_top_donations_template(update, ctx)
    assert state == _wz()["IGNORE_KEYWORDS"]
    assert ctx.user_data.get("top_donations_template") == "• {donate_user} — {donate_sum}"
    assert ctx.user_data.get("top_donations") is True


async def _scenario_wizard_no_save_draft(db) -> None:
    """§2.5 / §2.11 Extras and final dest have no Save draft; Cancel/Back stay."""
    from handlers.wizard import _go_advanced_options_prompt, _prompt_dest_step, _wz

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "Live {username}",
            "alert_type": "live",
            "twitch_username": "nodraftchan",
            "twitch_user_id": "9101",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    adv_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:next" in adv_cbs
    assert "advopt:draft" not in adv_cbs
    cap.note_pulse()
    cap.assert_turn("wizard_extras_no_draft")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "Live {username}",
            "alert_type": "live",
            "twitch_username": "nodraftchan",
            "twitch_user_id": "9101",
            "advanced_options_done": True,
            "strip_name_mentions": False,
            "attach_chat_button": False,
            "disable_link_preview": True,
        }
    )
    state = await _prompt_dest_step(update, ctx, "ru")
    assert state == _wz()["DEST_TYPE"]
    dest_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "dest:dm" in dest_cbs
    assert "dest:draft" not in dest_cbs
    cap.note_pulse()
    cap.assert_turn("wizard_dest_no_draft")


async def _scenario_wizard_unset_dest_enable_blocked(db) -> None:
    """§2 leftover paused alert without destination cannot be enabled."""
    from handlers.subscriptions import on_toggle
    from handlers.wizard import _go_advanced_options_prompt, _prompt_dest_step, _wz

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "Live {username}",
            "alert_type": "live",
            "twitch_username": "draftchan",
            "twitch_user_id": "9001",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    adv_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:draft" not in adv_cbs
    cap.note_pulse()
    cap.assert_turn("wizard_extras_no_save_draft")

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="draftchan",
        twitch_user_id="9001",
        message_template="Live {username}",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
        notify_on_live=True,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, f"toggle:{sub_id}", cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.prem.can_enable_more_async",
        new=AsyncMock(return_value=True),
    ):
        await on_toggle(update, ctx)
    edited = [
        str(c.kwargs.get("text") or (c.args[0] if c.args else "") or "")
        for c in query.edit_message_text.await_args_list
    ]
    need = t("draft_need_destination", "ru")
    assert any(need in e for e in edited), edited
    still = db.get_subscription(sub_id, _FREE_UID)
    assert still is not None and still.enabled is False
    cap.note_pulse()
    cap.assert_turn("wizard_draft_enable_blocked")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "Live {username}",
            "alert_type": "live",
            "twitch_username": "draftdest",
            "twitch_user_id": "9002",
            "advanced_options_done": True,
            "strip_name_mentions": False,
            "attach_chat_button": False,
            "disable_link_preview": True,
        }
    )
    state = await _prompt_dest_step(update, ctx, "ru")
    assert state == _wz()["DEST_TYPE"]
    dest_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "dest:draft" not in dest_cbs
    cap.note_pulse()
    cap.assert_turn("wizard_dest_no_save_draft")


async def _scenario_wizard_image_ask(db) -> None:
    """§2.6 Cover step — stream preview / GIF / video / game cover; Next continues."""
    from handlers.wizard import _go_image_ask_prompt, receive_image_ask, _wz
    from telegram.ext import ConversationHandler
    from twitch import (
        GAME_COVER_IMAGE_ID,
        STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID,
        STREAM_PREVIEW_IMAGE_ID,
        STREAM_VIDEO_PREVIEW_IMAGE_ID,
        is_game_cover_image,
        is_stream_file_video_preview_image,
        is_stream_preview_image,
        is_stream_video_preview_image,
    )

    application, bot = _app(db)
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    # No {game} in template — cover option must still appear.
    ctx.user_data["message_template"] = "hi {username}"
    state = await _go_image_ask_prompt(update, ctx, "ru")
    assert state == _wz()["IMAGE_ASK"]
    labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any(lab.startswith("⬜️ ") and "превью" in lab.lower() for lab in labels)
    assert any(lab.startswith("⬜️ ") and "gif" in lab.lower() for lab in labels)
    assert any(lab.startswith("⬜️ ") and "видео" in lab.lower() for lab in labels)
    assert any(lab.startswith("⬜️ ") and "обложк" in lab.lower() for lab in labels)
    assert any("сво" in lab.lower() for lab in labels)
    assert any(lab == "Далее" for lab in labels)
    assert not any("пропуст" in lab.lower() for lab in labels)
    cap.assert_turn("wizard_image_ask")

    update, _query = _cb_update(_FREE_UID, "image_ask:stream_preview", cap)
    cap.wrap(bot)
    state = await receive_image_ask(update, ctx)
    assert state == _wz()["IMAGE_ASK"]
    assert is_stream_preview_image(ctx.user_data.get("image_file_id"))
    assert ctx.user_data.get("image_file_id") == STREAM_PREVIEW_IMAGE_ID

    # Premium-gated GIF / muted video previews.
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        update, _query = _cb_update(_FREE_UID, "image_ask:stream_video_preview", cap)
        cap.wrap(bot)
        state = await receive_image_ask(update, ctx)
        assert state == _wz()["IMAGE_ASK"]
        assert is_stream_video_preview_image(ctx.user_data.get("image_file_id"))
        assert ctx.user_data.get("image_file_id") == STREAM_VIDEO_PREVIEW_IMAGE_ID

        update, _query = _cb_update(
            _FREE_UID, "image_ask:stream_file_video_preview", cap
        )
        cap.wrap(bot)
        state = await receive_image_ask(update, ctx)
        assert state == _wz()["IMAGE_ASK"]
        assert is_stream_file_video_preview_image(ctx.user_data.get("image_file_id"))
        assert (
            ctx.user_data.get("image_file_id") == STREAM_FILE_VIDEO_PREVIEW_IMAGE_ID
        )

    update, _query = _cb_update(_FREE_UID, "image_ask:game_cover", cap)
    cap.wrap(bot)
    state = await receive_image_ask(update, ctx)
    assert state == _wz()["IMAGE_ASK"]
    assert is_game_cover_image(ctx.user_data.get("image_file_id"))
    assert ctx.user_data.get("image_file_id") == GAME_COVER_IMAGE_ID
    toggled = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any(
        lab.startswith("✅ ") and ("обложк" in lab.lower() or "cover" in lab.lower())
        for lab in toggled
    )

    update, _query = _cb_update(_FREE_UID, "image_ask:next", cap)
    cap.wrap(bot)
    with patch(
        "handlers.wizard._go_after_image_step",
        new=AsyncMock(return_value=ConversationHandler.END),
    ) as after:
        state = await receive_image_ask(update, ctx)
    after.assert_awaited()
    assert is_game_cover_image(ctx.user_data.get("image_file_id"))


async def _scenario_upcoming_schedule_block_repeats(db) -> None:
    """§2 / §4 upcoming — «Один раз в день» in Extras + edit under remind."""
    from handlers.subscriptions import edit_menu, on_edit_bool_menu, on_edit_pick
    from handlers.wizard import (
        _go_advanced_options_prompt,
        receive_advanced_options_toggle,
        _wz,
    )

    # Create Extras: toggle present for upcoming, absent for live.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "soon",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    live_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:schedule_block_repeats" not in live_cbs
    cap.assert_turn("wizard_schedule_block_repeats_hidden_on_live")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "soon",
            "alert_type": "upcoming",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    upcoming_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:schedule_block_repeats" in upcoming_cbs
    cap.assert_turn("wizard_schedule_block_repeats_shown_on_upcoming")

    update, _query = _cb_update(
        _FREE_UID, "advopt:toggle:schedule_block_repeats", cap
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await receive_advanced_options_toggle(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    assert ctx.user_data.get("adv_want_schedule_block_repeats") is True
    cap.note_pulse()
    cap.assert_turn("wizard_schedule_block_repeats_toggled")

    # Edit: checkbox under «За сколько напомнить» when reminder is on.
    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="upcoming_block",
        twitch_user_id="200",
        message_template="soon {minutes}",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        notify_on_live=False,
        schedule_reminder_minutes=60,
        schedule_reminder_configured=True,
        schedule_reminder_block_repeats=False,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_pick(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:when", cap)
    from handlers.subscriptions import on_edit_section

    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_section(update, ctx)
    edit_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert f"edit_f:{sub_id}:sched_remind" in edit_cbs
    assert f"edit_f:{sub_id}:sched_block_reps" in edit_cbs

    update, _query = _cb_update(
        _FREE_UID, f"edit_f:{sub_id}:sched_block_reps", cap
    )
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_bool_menu(update, ctx)
    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None
    assert sub.schedule_reminder_block_repeats is True
    cap.assert_turn("subscriptions_edit_schedule_block_repeats")


async def _scenario_extras_edit_option_labels(db) -> None:
    """§2 / §4 — renamed Extras and editor option labels (RU)."""
    from handlers.subscriptions import edit_menu, on_edit_pick, start_edit_overlap
    from handlers.wizard import (
        _go_advanced_options_prompt,
        _go_after_image_step,
        receive_advanced_options_section,
        _wz,
    )

    new_live = (
        "Без упоминаний",
        "Только игры",
        "Игнор рестарта",
        "Повтор каждые N мин",
        "Защита от дублей",
        "Удалять прошлые",
    )
    old_labels = (
        "Очистка названия",
        "Категории",
        "Заглушка при рестарте",
        "Повторы",
        "Запрет перекрытия",
        "Запретить перекрытия",
        "Запретить повторы",
        "Удалять предыдущие",
    )

    def _assert_labels(labels: list[str], *, need: tuple[str, ...], where: str) -> None:
        joined = " | ".join(labels)
        for text in need:
            assert any(text in lab for lab in labels), f"{where}: missing {text!r} in {joined}"
        for text in old_labels:
            assert not any(text in lab for lab in labels), (
                f"{where}: stale {text!r} in {joined}"
            )

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "hi https://twitch.tv/x",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
        assert state == _wz()["ADVANCED_OPTIONS"]
        update, _query = _cb_update(_FREE_UID, "advopt:section:advanced", cap)
        state = await receive_advanced_options_section(update, ctx)
    assert state == _wz()["ADVANCED_OPTIONS"]
    _assert_labels(_inline_labels(cap), need=new_live, where="extras live")
    cap.assert_turn("wizard_extras_renamed_labels")

    ctx.user_data["adv_want_overlap"] = True
    ctx.user_data["advanced_options_done"] = True
    update = _msg_update(_FREE_UID, "x", cap)
    with patch(
        "handlers.wizard._go_category_filter_prompt",
        new=AsyncMock(return_value=_wz()["CATEGORY_FILTER"]),
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_after_image_step(update, ctx, "ru")
    assert state == _wz()["OVERLAP_OPTIONS"]
    # reply_text puts the prompt in args[0]; _BotCapture looks at args[1].
    overlap_texts = [
        str(c.args[1]) if len(c.args) > 1 else str(c.kwargs.get("text") or "")
        for c in bot.send_message.call_args_list
    ] + [
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in update.effective_message.reply_text.call_args_list
    ]
    assert any("Защита от дублей" in txt for txt in overlap_texts), overlap_texts
    _assert_labels(
        _inline_labels(cap),
        need=("Ждать, пока не удалят", "Пока сообщение последнее"),
        where="overlap screen",
    )
    cap.note_pulse()
    cap.assert_turn("wizard_overlap_renamed_labels")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "soon",
            "alert_type": "upcoming",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    _assert_labels(
        _inline_labels(cap),
        need=("Один раз в день", "Без упоминаний"),
        where="extras upcoming",
    )
    cap.assert_turn("wizard_upcoming_renamed_labels")

    live_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="label_live",
        twitch_user_id="201",
        message_template="hi",
        dest_type="channel",
        chat_id=-1001,
        thread_id=None,
        notify_on_live=True,
    )
    upcoming_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="label_upcoming",
        twitch_user_id="202",
        message_template="soon {minutes}",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        notify_on_live=False,
        schedule_reminder_minutes=60,
        schedule_reminder_configured=True,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{live_id}", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_pick(update, ctx)
    from handlers.subscriptions import on_edit_section

    for section in ("message", "when", "look"):
        update, _query = _cb_update(_FREE_UID, f"edit_sec:{live_id}:{section}", cap)
        with patch(
            "handlers.subscriptions.prem.advanced_mode_on",
            new=AsyncMock(return_value=True),
        ), patch("beta.is_enabled", return_value=True):
            await on_edit_section(update, ctx)
    _assert_labels(_inline_labels(cap), need=new_live, where="edit live")
    cap.assert_turn("subscriptions_edit_renamed_labels")

    update, _query = _cb_update(_FREE_UID, f"edit_f:{live_id}:overlap", cap)
    with patch(
        "handlers.subscriptions.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await start_edit_overlap(update, ctx)
    overlap_edit = "\n".join(cap.texts)
    assert "Защита от дублей" in overlap_edit, overlap_edit
    _assert_labels(
        _inline_labels(cap),
        need=("Ждать, пока не удалят", "Пока сообщение последнее"),
        where="edit overlap",
    )
    # Inline-only overlap screen; edit menu reply keyboard already applied.
    cap.note_pulse()
    cap.assert_turn("subscriptions_edit_overlap_renamed_labels")

    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{upcoming_id}", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_pick(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit_sec:{upcoming_id}:when", cap)
    from handlers.subscriptions import on_edit_section

    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ), patch("beta.is_enabled", return_value=True):
        await on_edit_section(update, ctx)
    _assert_labels(
        _inline_labels(cap),
        need=("Один раз в день",),
        where="edit upcoming",
    )
    cap.assert_turn("subscriptions_edit_upcoming_renamed_labels")


async def _scenario_subscriptions_edit_checkboxes(db) -> None:
    """§4 edit menu — boolean settings toggle via checkbox (no Yes/No)."""
    from handlers.subscriptions import edit_menu, on_edit_bool_menu, on_edit_pick

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="streamer",
        twitch_user_id="100",
        message_template="hi https://twitch.tv/streamer",
        dest_type="channel",
        chat_id=-1001,
        thread_id=None,
        disable_link_preview=True,
        attach_chat_button=False,
        delete_previous=False,
        strip_name_mentions=False,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_pick(update, ctx)

    for field in ("strip", "preview"):
        update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:{field}", cap)
        with patch(
            "handlers.subscriptions.prem.advanced_mode_on",
            new=AsyncMock(return_value=True),
        ), patch(
            "handlers.subscriptions.prem.has_feature",
            new=AsyncMock(return_value=True),
        ):
            await on_edit_bool_menu(update, ctx)
        edit_cbs = [
            b.callback_data or ""
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        ]
        assert any(cb.startswith(f"edit_f:{sub_id}:") for cb in edit_cbs)
        assert not any(cb.startswith(f"edit_set:{sub_id}:") for cb in edit_cbs)

    # delete_old / pin_message ask for minutes on enable (conv states in bot.py).
    from bot import (
        EDIT_DELETE_AGE,
        EDIT_PIN_UNPIN,
        receive_edit_delete_age,
        receive_edit_pin_unpin,
        start_edit_delete_age,
        start_edit_pin_unpin,
    )

    for starter, receiver, want_state, minutes in (
        (start_edit_delete_age, receive_edit_delete_age, EDIT_DELETE_AGE, "60"),
        (start_edit_pin_unpin, receive_edit_pin_unpin, EDIT_PIN_UNPIN, "0"),
    ):
        field = "delete_old" if starter is start_edit_delete_age else "pin_message"
        update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:{field}", cap)
        with patch(
            "premium.has_feature", new=AsyncMock(return_value=True)
        ):
            state = await starter(update, ctx)
        assert state == want_state
        update = _msg_update(_FREE_UID, minutes, cap)
        await receiver(update, ctx)

    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None
    assert sub.strip_name_mentions is True
    assert sub.attach_chat_button is False
    assert sub.disable_link_preview is False
    assert sub.delete_previous is True
    assert sub.notify_delete_fail is True
    assert sub.delete_previous_after_minutes == 60
    assert sub.pin_message is True
    assert sub.pin_unpin_after_minutes == 0
    edit_labels = {
        (b.callback_data or ""): b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    }
    assert f"edit_f:{sub_id}:delete_fail" not in edit_labels
    cap.assert_turn("subscriptions_edit_checkboxes")

async def _scenario_alert_settings_no_chat_button(db) -> None:
    """§2 / §4 — Extras and edit have no chat-button checkbox; leftover flag stays unused."""
    from handlers.subscriptions import edit_menu, on_edit_pick
    from handlers.wizard import _go_advanced_options_prompt, _wz
    from i18n import t

    chat_label = t("advanced_options_chat", "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await bot.send_message(_FREE_UID, "·", reply_markup=wizard_menu("ru"))
    update = _msg_update(_FREE_UID, "x", cap)
    ctx = _ctx(application)
    ctx.user_data.update(
        {
            "message_template": "hi https://twitch.tv/streamer",
            "alert_type": "live",
            "twitch_username": "streamer",
        }
    )
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ), patch("beta.is_enabled", return_value=True):
        state = await _go_advanced_options_prompt(update, ctx, "ru")
    assert state == _wz()["ADVANCED_OPTIONS"]
    extras_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    extras_labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "advopt:toggle:chat" not in extras_cbs
    assert not any(chat_label in text for text in extras_labels)
    cap.assert_turn("wizard_extras_no_chat_button")

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="streamer",
        twitch_user_id="100",
        message_template="hi",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        attach_chat_button=True,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_pick(update, ctx)
    edit_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    edit_labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert f"edit_f:{sub_id}:chat_button" not in edit_cbs
    assert not any(chat_label in text for text in edit_labels)
    cap.assert_turn("subscriptions_edit_no_chat_button")


async def _scenario_subscriptions_delete(db) -> None:
    """§4 delete flow — type pick has no multi-delete; list has Delete several; pick; delete-all No."""
    from handlers.subscriptions import (
        delete_menu,
        list_subscriptions,
        on_delete_all,
        on_delete_all_confirm,
        on_delete_type,
        on_list_type,
        on_menu_subs_delete,
    )

    # Own owner id + one subscription per alert type: the type step and the
    # pick list stay the same no matter what other scenarios leave on _FREE_UID.
    owner = 900_778
    sub_id = _seed_live_sub(db, owner)
    db.add_subscription(
        owner_id=owner,
        twitch_username="streamer_end",
        twitch_user_id="101",
        message_template="ended {streamer}",
        dest_type="dm",
        chat_id=owner,
        thread_id=None,
        notify_on_live=False,
        notify_on_end=True,
    )

    application, bot = _app(db)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(owner, btn("list", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions._deleted_subscriptions_cart_enabled",
        return_value=True,
    ), patch(
        "handlers.subscriptions._pause_notifications_enabled",
        return_value=True,
    ), patch(
        "handlers.subscriptions._share_enabled",
        return_value=False,
    ):
        await list_subscriptions(update, ctx)
    type_pick_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    # Multi-type → alert-type pick: cart/pause yes, multi-delete only after list.
    assert "list_type:live" in type_pick_cbs
    assert "list_type:end" in type_pick_cbs
    assert "menu_subs:cart" in type_pick_cbs
    assert "menu_subs:pause" in type_pick_cbs
    assert "menu_subs:delete" not in type_pick_cbs
    assert btn("delete", "ru") == "🗑 Удалить несколько"
    cap.assert_turn("subscriptions_list_type_pick_no_multidelete")

    update, _query = _cb_update(owner, "list_type:live", cap)
    ctx = _ctx(application, dict(ctx.user_data))
    await on_list_type(update, ctx)
    list_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "menu_subs:delete" in list_cbs
    cap.assert_turn("subscriptions_list_multidelete_entry")

    update, _query = _cb_update(owner, "menu_subs:delete", cap)
    ctx = _ctx(application, dict(ctx.user_data))
    with patch("handlers.subscriptions._pulse_reply_keyboard", new_callable=AsyncMock):
        await on_menu_subs_delete(update, ctx)
    pick_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    # Two alert types → the menu first asks which type to delete.
    assert "delete_type:live" in pick_cbs
    assert "delete_type:end" in pick_cbs
    update, _query = _cb_update(owner, "delete_type:live", cap)
    await on_delete_type(update, ctx)
    pick_cbs = [
        (b.callback_data or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert f"delete_sel:{sub_id}" in pick_cbs
    assert "delete_go" in pick_cbs
    assert "delete_all" in pick_cbs
    # Multi-select pick has no Cancel; sticky main menu is pulsed (patched → note).
    cap.note_pulse()
    cap.assert_turn("subscriptions_list_multidelete_pick")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(owner, btn("delete", "ru"), cap)
    ctx = _ctx(application)
    with patch("handlers.subscriptions._pulse_reply_keyboard", new_callable=AsyncMock):
        await delete_menu(update, ctx)
    cap.note_pulse()
    cap.assert_turn("subscriptions_delete_pick")

    update, _query = _cb_update(owner, "delete_type:live", cap)
    ctx = _ctx(application, dict(ctx.user_data))
    await on_delete_type(update, ctx)
    update, _query = _cb_update(owner, "delete_all", cap)
    await on_delete_all(update, ctx)
    cap.assert_turn("subscriptions_delete_all_confirm")

    update, query = _cb_update(owner, "delete_all:no", cap)
    await on_delete_all_confirm(update, ctx)
    query.edit_message_text.assert_awaited()
    markup = query.edit_message_text.call_args.kwargs.get("reply_markup")
    assert markup is not None
    back_cbs = [
        btn.callback_data or ""
        for row in markup.inline_keyboard
        for btn in row
    ]
    # «No» returns to the same pick list, not to the confirm dialog.
    assert "delete_all" in back_cbs
    assert f"delete_sel:{sub_id}" in back_cbs


async def _scenario_subscriptions_edit_game_alert(db) -> None:
    """§4/§6 game alert editor — filters menu; Exclude 18+ checkbox; tags step has Cancel."""
    from db.models import WatchPrefs, dump_category_watch_prefs
    from handlers.subscriptions import (
        edit_menu,
        on_edit_game_mature,
        on_edit_pick,
        start_edit_game_field,
    )

    prefs = WatchPrefs(
        categories=[{"id": "509658", "name": "Just Chatting"}],
        exclude_mature=True,
    )
    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="Just Chatting",
        twitch_user_id=f"cw:{_FREE_UID}:flow",
        message_template="game",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        from_watch_suggest=True,
        category_watch_prefs=dump_category_watch_prefs(prefs),
        notify_on_live=True,
        suppress_repeat_minutes=60,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    await on_edit_pick(update, ctx)
    edit_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert f"edit_g:{sub_id}:tags" in edit_cbs
    assert f"edit_g:{sub_id}:viewers" in edit_cbs
    assert f"edit_g:{sub_id}:language" in edit_cbs
    assert f"edit_g:{sub_id}:mature" in edit_cbs
    assert f"edit_g:{sub_id}:delivery" in edit_cbs
    assert f"edit_g:{sub_id}:cooldown" in edit_cbs
    mature_labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
        if (b.callback_data or "") == f"edit_g:{sub_id}:mature"
    ]
    assert mature_labels and mature_labels[-1].startswith("✅ ")

    update, _query = _cb_update(_FREE_UID, f"edit_g:{sub_id}:mature", cap)
    await on_edit_game_mature(update, ctx)
    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None
    from db.models import parse_category_watch_prefs

    updated = parse_category_watch_prefs(sub.category_watch_prefs)
    assert updated is not None
    assert updated.exclude_mature is False
    mature_off = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
        if (b.callback_data or "") == f"edit_g:{sub_id}:mature"
    ]
    assert mature_off and mature_off[-1].startswith("⬜️ ")
    assert not any(
        (b.callback_data or "").startswith("watch_mature:")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    )

    cap.markups.clear()
    cap.pulsed_wizard = False

    async def _pulse(*_a, **_k):
        cap.note_pulse()

    update, _query = _cb_update(_FREE_UID, f"edit_g:{sub_id}:tags", cap)
    with patch("handlers.subscriptions._pulse_wizard_keyboard", new=_pulse):
        state = await start_edit_game_field(update, ctx)
    from bot import EDIT_REPEAT

    assert state == EDIT_REPEAT
    assert ctx.user_data.get("edit_game_field") == "tags"
    cap.assert_turn("subscriptions_edit_game_tags")
    assert db.delete_subscription(sub_id, _FREE_UID)


async def _scenario_subscriptions_edit_ignore_keywords(db) -> None:
    """§4 edit — ignore keywords: Cancel + Clear when list non-empty; Cancel when empty."""
    from handlers.subscriptions import start_edit_ignore_keywords

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="streamer",
        twitch_user_id="100",
        message_template="hi",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        ignore_keywords="irl, chatting",
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:ignore_keywords", cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await start_edit_ignore_keywords(update, ctx)
    from bot import EDIT_IGNORE_KEYWORDS

    assert state == EDIT_IGNORE_KEYWORDS
    cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ignore_keywords:cancel" in cbs
    assert "ignore_keywords:clear" in cbs
    assert "ignore_keywords:global_toggle" in cbs
    cap.assert_turn("subscriptions_edit_ignore_keywords")

    assert db.update_subscription(sub_id, _FREE_UID, ignore_keywords="")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:ignore_keywords", cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await start_edit_ignore_keywords(update, ctx)
    assert state == EDIT_IGNORE_KEYWORDS
    cbs_empty = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ignore_keywords:cancel" in cbs_empty
    assert "ignore_keywords:clear" not in cbs_empty
    cap.assert_turn("subscriptions_edit_ignore_keywords_empty")
    assert db.delete_subscription(sub_id, _FREE_UID)


async def _scenario_subscriptions_edit_pick(db) -> None:
    from handlers.subscriptions import edit_menu, on_edit_pick

    sub_id = _seed_live_sub(db, _FREE_UID)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    cap.wrap(bot)
    with patch("handlers.subscriptions.prem.advanced_mode_on", new=AsyncMock(return_value=False)):
        await on_edit_pick(update, ctx)
    cap.assert_turn("subscriptions_edit_pick")


async def _scenario_subscriptions_edit_type_copy(db) -> None:
    """§4 edit menu — change type / copy+change with Cancel on type pick."""
    from handlers.subscriptions import (
        edit_menu,
        on_edit_change_type_click,
        on_edit_copy_change_click,
        on_edit_pick,
        on_edit_type_pick_cancel,
    )

    sub_id = _seed_live_sub(db, _FREE_UID)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    cap.wrap(bot)
    with patch("handlers.subscriptions.prem.advanced_mode_on", new=AsyncMock(return_value=True)):
        await on_edit_pick(update, ctx)
    cap.assert_turn("subscriptions_edit_menu")

    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:change_type", cap)
    await on_edit_change_type_click(update, ctx)
    cap.assert_turn("subscriptions_edit_change_type_pick")

    update, _query = _cb_update(_FREE_UID, f"edit_type_pick_cancel:change:{sub_id}", cap)
    await on_edit_type_pick_cancel(update, ctx)
    _query.edit_message_text.assert_awaited()

    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:copy_change", cap)
    await on_edit_copy_change_click(update, ctx)
    cap.assert_turn("subscriptions_edit_copy_change_pick")

    update, _query = _cb_update(_FREE_UID, f"edit_type_pick_cancel:copy:{sub_id}", cap)
    await on_edit_type_pick_cancel(update, ctx)
    _query.edit_message_text.assert_awaited()


async def _scenario_subscriptions_edit_test_alert(db) -> None:
    """§4 edit menu — «Send test alert» delivers to the saved destination."""
    from handlers.subscriptions import (
        edit_menu,
        on_edit_pick,
        on_edit_test_alert_click,
    )

    sub_id = _seed_live_sub(db, _FREE_UID)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    cap.wrap(bot)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ):
        await on_edit_pick(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:other", cap)
    from handlers.subscriptions import on_edit_section

    with patch(
        "handlers.subscriptions.prem.advanced_mode_on", new=AsyncMock(return_value=True)
    ):
        await on_edit_section(update, ctx)
    assert any(
        (b.callback_data or "") == f"edit_f:{sub_id}:test_alert"
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ), cap.markups

    sent: list[str] = []

    async def _send(chat_id, text, **kwargs):
        sent.append(str(text))
        return SimpleNamespace(message_id=1, chat_id=chat_id)

    update, query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:test_alert", cap)
    cap.wrap(bot)
    bot.send_message = AsyncMock(side_effect=_send)
    with patch(
        "handlers.delivery._send_test", new=AsyncMock(return_value=None)
    ), patch(
        "handlers.delivery.resolve_setup_test_stream",
        new=AsyncMock(return_value=None),
    ), patch(
        "dm_topics.resolve_alert_thread_id",
        new=AsyncMock(return_value=None),
    ):
        await on_edit_test_alert_click(update, ctx)
    query.answer.assert_awaited()
    assert any("Тестовое оповещение отправлено" in m for m in sent), sent


async def _scenario_subscriptions_edit_sections(db) -> None:
    """§4 edit menu — sectioned root, per-section value labels, Back to root."""
    from handlers.subscriptions import (
        edit_menu,
        on_edit_bool_menu,
        on_edit_pick,
        on_edit_section,
    )

    sub_id = _seed_live_sub(db, _FREE_UID)
    db.update_subscription(sub_id, _FREE_UID, dest_type="channel", chat_id=-1004242)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    cap.wrap(bot)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_pick(update, ctx)
    root_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    for section in ("message", "when", "look", "other"):
        assert f"edit_sec:{sub_id}:{section}" in root_cbs, root_cbs
    assert f"edit_f:{sub_id}:dest" in root_cbs
    # Test alert lives under «Куда отправлять» on the root screen.
    assert f"edit_f:{sub_id}:test_alert" in root_cbs, root_cbs
    cap.markups.clear()
    cap.texts.clear()

    update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:when", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_section(update, ctx)
    when_kb = [
        (b.callback_data or "", b.text or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    when_cbs = {cb for cb, _text in when_kb}
    assert f"edit_f:{sub_id}:delay" in when_cbs, when_kb
    assert f"edit_f:{sub_id}:ignore_keywords" in when_cbs, when_kb
    labels = dict(when_kb)
    assert labels[f"edit_f:{sub_id}:delay"].startswith("Отложенная отправка:")
    assert when_kb[-1][0] == f"edit_sec:{sub_id}:root", when_kb[-1]
    assert ctx.user_data.get("edit_section") == "when"
    cap.markups.clear()
    cap.texts.clear()

    # Toggling a field inside a section reshows that same section.
    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:strip", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_bool_menu(update, ctx)
    msg_kb = [
        (b.callback_data or "", b.text or "")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    msg_cbs = {cb for cb, _text in msg_kb}
    assert f"edit_f:{sub_id}:template" in msg_cbs, msg_kb
    assert msg_kb[-1][0] == f"edit_sec:{sub_id}:root", msg_kb[-1]
    assert ctx.user_data.get("edit_section") == "message"
    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None and bool(sub.strip_name_mentions)
    cap.markups.clear()
    cap.texts.clear()

    update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:root", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_section(update, ctx)
    back_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert f"edit_sec:{sub_id}:message" in back_cbs, back_cbs
    assert f"edit_f:{sub_id}:dest" in back_cbs, back_cbs
    assert ctx.user_data.get("edit_section") == "root"
    cap.markups.clear()
    cap.texts.clear()

    update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:other", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_section(update, ctx)
    other_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert f"edit_f:{sub_id}:test_alert" not in other_cbs, other_cbs
    assert f"edit_sec:{sub_id}:root" in other_cbs, other_cbs
    cap.assert_turn("subscriptions_edit_sections")
    assert db.delete_subscription(sub_id, _FREE_UID)


async def _scenario_subscriptions_edit_template_back_finish(db) -> None:
    """§4 — edit-template step has « Назад» to its section; «Подписка обновлена»
    carries «Завершить редактирование» which returns to the edit menu."""
    from telegram.ext import ConversationHandler

    from bot import receive_edit_template
    from handlers.subscriptions import (
        edit_menu,
        on_edit_pick,
        on_edit_section,
        start_edit_template,
    )
    from handlers.wizard import on_wizard_draft_finish, receive_strip_name_toggle

    sub_id = _seed_live_sub(db, _FREE_UID)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("edit", "ru"), cap)
    ctx = _ctx(application)
    await edit_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit:{sub_id}", cap)
    cap.wrap(bot)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_pick(update, ctx)
    update, _query = _cb_update(_FREE_UID, f"edit_sec:{sub_id}:message", cap)
    with patch(
        "handlers.subscriptions.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        await on_edit_section(update, ctx)
    cap.markups.clear()
    cap.texts.clear()

    # Template step exposes « Назад» next to «Отменить».
    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:template", cap)
    await start_edit_template(update, ctx)
    tpl_cbs = _inline_callbacks(cap)
    assert "strip_name:back" in tpl_cbs, tpl_cbs
    assert "strip_name:cancel" in tpl_cbs, tpl_cbs
    cap.assert_turn("subscriptions_edit_template_prompt")

    # « Назад» returns to the «Сообщение» section of the edit menu.
    update, _query = _cb_update(_FREE_UID, "strip_name:back", cap)
    with patch(
        "handlers.wizard.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        state = await receive_strip_name_toggle(update, ctx)
    assert state == ConversationHandler.END, state
    back_cbs = _inline_callbacks(cap)
    assert f"edit_f:{sub_id}:template" in back_cbs, back_cbs
    assert f"edit_sec:{sub_id}:root" in back_cbs, back_cbs
    assert ctx.user_data.get("edit_section") == "message"
    cap.markups.clear()
    cap.texts.clear()

    # Saving a new template → «Подписка обновлена» with continue + finish.
    update, _query = _cb_update(_FREE_UID, f"edit_f:{sub_id}:template", cap)
    await start_edit_template(update, ctx)
    cap.markups.clear()
    cap.texts.clear()
    update = _msg_update(_FREE_UID, "Live {username} {url}", cap)
    state = await receive_edit_template(update, ctx)
    assert state == ConversationHandler.END, state
    upd_cbs = _inline_callbacks(cap)
    assert f"edit:{sub_id}" in upd_cbs, upd_cbs
    assert f"wzfinish:{sub_id}" in upd_cbs, upd_cbs
    cap.markups.clear()
    cap.texts.clear()

    # «Завершить редактирование» on a live sub → back to the edit menu root.
    update, _query = _cb_update(_FREE_UID, f"wzfinish:{sub_id}", cap)
    with patch(
        "handlers.wizard.prem.advanced_mode_on",
        new=AsyncMock(return_value=True),
    ):
        state = await on_wizard_draft_finish(update, ctx)
    assert state == ConversationHandler.END, state
    fin_cbs = _inline_callbacks(cap)
    assert f"edit_sec:{sub_id}:message" in fin_cbs, fin_cbs
    # Inline edit menu; the sticky main reply keyboard is the escape hatch.
    cap.note_pulse()
    cap.assert_turn("subscriptions_edit_template_finish")
    assert db.delete_subscription(sub_id, _FREE_UID)


async def _scenario_share_alert_offer(db) -> None:
    """§1 deep link share — first start skips demo; decline; accept; dup prompt."""
    from bot import LANG_SELECT, receive_language, start as bot_start
    from db.models import _subscription_cart_snapshot
    from handlers.subscriptions import (
        offer_shared_alert,
        on_share_accept,
        on_share_decline,
        on_share_dup_continue,
    )
    from i18n import t as tr

    sub_id = _seed_live_sub(db, _FREE_UID)
    sub = db.get_subscription(sub_id, _FREE_UID)
    assert sub is not None
    token = db.ensure_alert_share_token(
        _FREE_UID, sub_id, _subscription_cart_snapshot(sub)
    )

    # First /start via share_* → language pick; after lang — no demo seed + share offer.
    newbie = _FREE_UID + 11
    assert not db.user_exists(newbie)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(newbie, "/start", cap)
    ctx = _ctx(application)
    ctx.args = [f"share_{token}"]
    with patch("bot.sync_stream_chat_menu_button", new=AsyncMock()):
        state = await bot_start(update, ctx)
    assert state == LANG_SELECT
    assert ctx.user_data.get("pending_share_token") == token
    assert ctx.user_data.get("first_welcome") is True
    assert db.user_exists(newbie)
    assert db.get_subscriptions_by_owner(newbie) == []

    update, _query = _cb_update(newbie, "lang:ru", cap)
    with patch("bot.sync_stream_chat_menu_button", new=AsyncMock()), patch(
        "bot._pulse_reply_keyboard", new=AsyncMock()
    ), patch(
        "bot.offer_shared_alert", new=AsyncMock()
    ) as offer_mock:
        await receive_language(update, ctx)
    offer_mock.assert_awaited_once()
    assert offer_mock.await_args.args[-1] == token
    assert db.get_subscriptions_by_owner(newbie) == []
    assert db.get_welcome_demo_due_at(newbie) is None
    assert "pending_share_token" not in ctx.user_data
    # Language pick removed; single welcome+menu send (share offer mocked).
    assert bot.send_message.await_count >= 1

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    await offer_shared_alert(bot, db, _FREE_UID, "ru", token)
    cap.assert_turn("share_offer")

    update, _query = _cb_update(_FREE_UID, "share_decline", cap)
    ctx = _ctx(application)
    await on_share_decline(update, ctx)
    _query.edit_message_text.assert_awaited()

    # Fresh recipient: first accept creates exactly one sub.
    stranger = _FREE_UID + 9
    db.upsert_user(stranger)
    db.set_user_locale(stranger, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(stranger, f"share_accept:{token}", cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ):
        await on_share_accept(update, ctx)
    assert len(db.get_subscriptions_by_owner(stranger)) == 1
    sent = [
        (c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    ]
    assert any("создано" in str(t) for t in sent)
    bot.delete_message.assert_awaited()

    # Same link again → channel_dup_prompt, no second row.
    update, query = _cb_update(stranger, f"share_accept:{token}", cap)
    with patch(
        "handlers.subscriptions.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ):
        await on_share_accept(update, ctx)
    assert len(db.get_subscriptions_by_owner(stranger)) == 1
    assert query.edit_message_text.await_args.args[0] == tr(
        "channel_dup_prompt", "ru"
    )
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert f"share_dup:edit:{db.get_subscriptions_by_owner(stranger)[0].id}" in cbs
    assert f"share_dup:continue:{token}" in cbs

    # Continue still allowed (same as wizard) — creates one more.
    update, query = _cb_update(stranger, f"share_dup:continue:{token}", cap)
    with patch(
        "handlers.subscriptions.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ):
        await on_share_dup_continue(update, ctx)
    assert len(db.get_subscriptions_by_owner(stranger)) == 2


async def _scenario_premium_gift(db) -> None:
    """§ Premium gift (beta): plan screen Back; customize Skip; redeem decline."""
    from handlers.premium_gift import (
        maybe_offer_pending_gift,
        on_gift_decline,
        on_gift_skip_img,
        on_gift_skip_msg,
        start_gift_customize,
    )
    from i18n import premium_gift_keyboard
    from premium_handlers import on_premium_callback

    buyer = _FREE_UID + 21
    db.upsert_user(buyer)
    db.set_user_locale(buyer, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(buyer, "premium:gift", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True), patch(
        "handlers.premium_gift.gift_enabled", return_value=True
    ):
        await on_premium_callback(update, ctx)
    query.edit_message_text.assert_awaited()
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    assert markup_has_escape_hatch(markup), "premium gift plans missing Back"
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:feat_back" in cbs
    assert "premium:gift_month" in cbs
    assert markup_has_escape_hatch(premium_gift_keyboard("ru", user_id=buyer))

    gift = db.create_premium_gift(
        buyer_id=buyer, kind="month", charge_id="stx_flow_gift", stars=100
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    update = _msg_update(buyer, "pay_done", cap)
    ctx = _ctx(application)
    await start_gift_customize(update, ctx, token=gift.token)
    cap.assert_turn("premium_gift_ask_message")

    update, query = _cb_update(buyer, "premium:gift_skip_msg", cap)
    await on_gift_skip_msg(update, ctx)
    cap.assert_turn("premium_gift_ask_image")

    update, query = _cb_update(buyer, "premium:gift_skip_img", cap)
    await on_gift_skip_img(update, ctx)
    cap.assert_turn("premium_gift_link_ready")
    ready = db.get_premium_gift(gift.token)
    assert ready is not None and ready.status == "ready"

    recipient = _FREE_UID + 22
    db.upsert_user(recipient)
    db.set_user_locale(recipient, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    ctx.user_data["pending_gift_token"] = gift.token
    await maybe_offer_pending_gift(ctx, recipient, "ru")
    cap.assert_turn("premium_gift_offer")

    update, query = _cb_update(recipient, "gift_decline", cap)
    await on_gift_decline(update, ctx)
    query.edit_message_text.assert_awaited()


async def _scenario_twitch_link_wizard_offer(db) -> None:
    """§12 Twitch URL in DM outside wizard — offer create; decline; accept starts wizard."""
    from telegram.constants import ChatType
    from telegram.ext import ConversationHandler

    from handlers.wizard import (
        _wz,
        offer_twitch_link_wizard,
        on_twitch_link_decline,
        on_twitch_link_start,
    )

    twitch = MagicMock()
    twitch.parse_username = MagicMock(return_value="shroud")

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "https://www.twitch.tv/shroud", cap)
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    await offer_twitch_link_wizard(update, ctx)
    cap.assert_turn("twitch_link_offer")

    update, query = _cb_update(_FREE_UID, "twitch_link:decline", cap)
    await on_twitch_link_decline(update, ctx)
    query.edit_message_text.assert_awaited()

    # Template text that only *contains* a Twitch URL must not offer.
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(
        _FREE_UID, "Стрим: https://twitch.tv/shroud — заходите!", cap
    )
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    await offer_twitch_link_wizard(update, ctx)
    update.effective_message.reply_text.assert_not_awaited()

    # Same update after edit-template save (ConversationHandler.END) — skip flag.
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "https://twitch.tv/shroud", cap)
    update.update_id = 4242
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    ctx.chat_data["_skip_twitch_link_offer_update_id"] = 4242
    await offer_twitch_link_wizard(update, ctx)
    update.effective_message.reply_text.assert_not_awaited()
    assert "_skip_twitch_link_offer_update_id" not in ctx.chat_data

    # Mid-wizard: same URL must not offer again.
    application, bot = _app(db, twitch=twitch)
    conv = MagicMock()
    key = (_FREE_UID, _FREE_UID)
    conv._get_key = MagicMock(return_value=key)
    conv._conversations = {key: 0}
    application.bot_data["main_conv"] = conv
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "https://twitch.tv/shroud", cap)
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    await offer_twitch_link_wizard(update, ctx)
    update.effective_message.reply_text.assert_not_awaited()

    # Accept → alert-type step + pending channel for prefill.
    # Drop unfinished drafts left by earlier wizard scenarios on the shared db.
    for sub in list(db.get_subscriptions_by_owner(_FREE_UID)):
        if (not sub.enabled) and (not sub.is_demo) and (not sub.destination_ready()):
            db.delete_subscription(int(sub.id), _FREE_UID, to_cart=False)
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(_FREE_UID, "twitch_link:start:shroud", cap)
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    state = await on_twitch_link_start(update, ctx)
    assert state == _wz()["ALERT_TYPE"]
    assert ctx.user_data.get("pending_twitch_channel") == "shroud"
    cap.assert_turn("twitch_link_wizard_started")

    # Prefill channel attaches inline Cancel (sticky stays main_menu).
    from handlers.wizard import _go_channel_prompt

    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, "x", cap)
    update.effective_chat = SimpleNamespace(id=_FREE_UID, type=ChatType.PRIVATE)
    ctx = _ctx(application)
    ctx.user_data["alert_type"] = "live"
    ctx.user_data["pending_twitch_channel"] = "shroud"
    with patch(
        "handlers.wizard.receive_channel",
        new=AsyncMock(return_value=42),
    ):
        await _go_channel_prompt(update, ctx, "ru")
    assert update.effective_message.reply_text.await_count >= 1
    first = update.effective_message.reply_text.await_args_list[0]
    markup = first.kwargs.get("reply_markup")
    assert markup is not None
    labels = {
        (b.text if hasattr(b, "text") else b)
        for row in markup.inline_keyboard
        for b in row
    }
    cbs = {
        (b.callback_data if hasattr(b, "callback_data") else None)
        for row in markup.inline_keyboard
        for b in row
    }
    assert btn("wizard_cancel", "ru") in labels
    assert "wizard_nav:cancel" in cbs
    assert "shroud" in str(first.args[0] if first.args else first.kwargs.get("text"))


async def _scenario_subscriptions_list_pages(db) -> None:
    """§4 list pagination — long list yields pages; flip keeps working."""
    from handlers.subscriptions import (
        _PICK_PAGE_SIZE,
        list_subscriptions,
        on_list_page,
    )

    # Earlier scenarios may leave mixed alert types; list then stops at type pick
    # without list_pages. Keep this case single-type (live only).
    for sub in list(db.get_subscriptions_by_owner(_FREE_UID)):
        db.delete_subscription(sub.id, _FREE_UID, to_cart=False)

    for i in range(_PICK_PAGE_SIZE + 4):
        db.add_subscription(
            owner_id=_FREE_UID,
            twitch_username=f"pagechan{i}",
            twitch_user_id=f"page{i}",
            message_template=("Live {username} " + ("настройки " * 40)),
            dest_type="dm",
            chat_id=_FREE_UID,
            thread_id=None,
            delay_minutes=i,
            ignore_keywords="kw " * 20,
            enabled=False,
        )

    application, bot = _app(db)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("list", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.beta_features.is_enabled", return_value=False
    ):
        await list_subscriptions(update, ctx)
    cap.assert_turn("subscriptions_list_paged")
    pages = ctx.user_data.get("list_pages") or []
    # More cards than _PICK_PAGE_SIZE → at least two pages even with short lines.
    assert len(pages) > 1
    assert len(pages[0][1]) == _PICK_PAGE_SIZE
    update, query = _cb_update(_FREE_UID, "list_page:1", cap)
    await on_list_page(update, ctx)
    query.edit_message_text.assert_awaited()


async def _scenario_schedule_deep(db) -> None:
    from handlers.stream_schedule import stream_schedule_confirm_callback

    async def _pulse(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, _query = _cb_update(_FREE_UID, "stream_sched:confirm:1", cap)
    cap.wrap(bot)
    with patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse):
        await stream_schedule_confirm_callback(update, ctx)
    cap.assert_turn("stream_schedule_game")


async def _scenario_schedule_vacation(db) -> None:
    """§5 Режим отпуска — календарь начала и автовыход с Cancel."""
    from handlers.stream_schedule import (
        start_stream_schedule,
        stream_schedule_mode_callback,
        stream_schedule_vacation_auto_callback,
        stream_schedule_vacation_callback,
        stream_schedule_vacation_manage_callback,
    )
    from i18n import (
        stream_schedule_vacation_active_keyboard,
        stream_schedule_vacation_auto_keyboard,
    )
    from telegram.ext import ConversationHandler

    async def _pulse(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    db.set_schedule_utc_offset_minutes(_FREE_UID, 180)
    with patch(
        "handlers.stream_schedule.beta_features.is_enabled", return_value=True
    ), patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse), patch(
        "handlers.stream_schedule._owner_vacation_active",
        new=AsyncMock(return_value=False),
    ), patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await start_stream_schedule(update, ctx)
        cap.assert_turn("stream_schedule_mode")
        update, _query = _cb_update(_FREE_UID, "stream_sched:mode:vacation", cap)
        cap.wrap(bot)
        await stream_schedule_mode_callback(update, ctx)
        cap.assert_turn("stream_schedule_vacation_start")
        update, _query = _cb_update(_FREE_UID, "vac:month:2026-09", cap)
        await stream_schedule_vacation_callback(update, ctx)
        cap.assert_turn("stream_schedule_vacation_days")
        update, _query = _cb_update(_FREE_UID, "vac:date:0", cap)
        await stream_schedule_vacation_callback(update, ctx)
        cap.assert_turn("stream_schedule_vacation_end")
        update, _query = _cb_update(_FREE_UID, "vac:date:1", cap)
        await stream_schedule_vacation_callback(update, ctx)
        cap.assert_turn("stream_schedule_vacation_auto")

    assert markup_has_escape_hatch(stream_schedule_vacation_auto_keyboard("ru"))
    assert markup_has_escape_hatch(stream_schedule_vacation_active_keyboard("ru"))
    update, _query = _cb_update(_FREE_UID, "stream_sched:vac_auto:0", cap)
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch("premium_handlers.send_premium_screen", new=AsyncMock()):
        state = await stream_schedule_vacation_auto_callback(update, ctx)
    assert state == ConversationHandler.END

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    db.set_schedule_utc_offset_minutes(_FREE_UID, 180)
    with patch(
        "handlers.stream_schedule.beta_features.is_enabled", return_value=True
    ), patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse), patch(
        "handlers.stream_schedule._owner_vacation_active",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await start_stream_schedule(update, ctx)
        update, _query = _cb_update(_FREE_UID, "stream_sched:mode:vacation", cap)
        cap.wrap(bot)
        state = await stream_schedule_mode_callback(update, ctx)
        cap.assert_turn("stream_schedule_vacation_already")
    from handlers.stream_schedule import _owner_vacation_active, _sched_states

    assert state == _sched_states()["STREAM_SCHEDULE_MODE"]

    # Local vacation marker is enough when Helix broadcaster id is unknown.
    db.set_vacation_auto_exit_at(_FREE_UID, "2099-01-01T00:00:00Z")
    application, bot = _app(db)
    assert await _owner_vacation_active(db, application.bot_data["twitch"], _FREE_UID) is True
    db.set_vacation_auto_exit_at(_FREE_UID, None)
    db.set_vacation_ends_at(_FREE_UID, "2099-01-01T00:00:00Z")
    assert await _owner_vacation_active(db, application.bot_data["twitch"], _FREE_UID) is True
    db.set_vacation_ends_at(_FREE_UID, None)

    update, _query = _cb_update(_FREE_UID, "stream_sched:vac_manage:fix", cap)
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.stream_schedule._prompt_vacation_start",
        new=AsyncMock(return_value=_sched_states()["STREAM_SCHEDULE_VACATION"]),
    ) as start_vac:
        state = await stream_schedule_vacation_manage_callback(update, ctx)
    start_vac.assert_awaited()
    assert state == _sched_states()["STREAM_SCHEDULE_VACATION"]

    update, _query = _cb_update(_FREE_UID, "stream_sched:vac_manage:exit", cap)
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.stream_schedule._start_schedule_publish_auth",
        new=AsyncMock(return_value=ConversationHandler.END),
    ) as auth:
        state = await stream_schedule_vacation_manage_callback(update, ctx)
    auth.assert_awaited()
    assert state == ConversationHandler.END
    assert ctx.application.bot_data["pending_schedule_vacations"][_FREE_UID] == {
        "action": "disable"
    }

    # Free user: day / vacation / skip_today modes are Premium-gated at entry.
    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "stream_sched:mode:day")
    ctx = _ctx(application)
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch("premium_handlers.send_premium_screen", new=AsyncMock()) as premium:
        state = await stream_schedule_mode_callback(update, ctx)
    assert state == ConversationHandler.END
    premium.assert_awaited()
    update, _query = _cb_update(_FREE_UID, "stream_sched:mode:vacation")
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch("premium_handlers.send_premium_screen", new=AsyncMock()) as premium2:
        state = await stream_schedule_mode_callback(update, ctx)
    assert state == ConversationHandler.END
    premium2.assert_awaited()
    update, _query = _cb_update(_FREE_UID, "stream_sched:mode:skip_today")
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch("premium_handlers.send_premium_screen", new=AsyncMock()) as premium3:
        state = await stream_schedule_mode_callback(update, ctx)
    assert state == ConversationHandler.END
    premium3.assert_awaited()


async def _scenario_schedule_skip_today(db) -> None:
    """§5 Пропустить сегодняшний эфир — Premium + OAuth, Cancel на экране режима."""
    from handlers.stream_schedule import (
        _pending_schedule_skip_today,
        _sched_states,
        start_stream_schedule,
        stream_schedule_mode_callback,
    )
    from i18n import stream_schedule_mode_keyboard
    from telegram.ext import ConversationHandler

    assert markup_has_escape_hatch(stream_schedule_mode_keyboard("ru"))
    mode_cbs = {
        (b.callback_data or "")
        for row in stream_schedule_mode_keyboard("ru").inline_keyboard
        for b in row
    }
    assert "stream_sched:mode:skip_today" in mode_cbs
    assert "stream_sched:cancel" in mode_cbs

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)

    async def _pulse(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    update = _msg_update(_FREE_UID, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    db.set_schedule_utc_offset_minutes(_FREE_UID, 180)
    with patch(
        "handlers.stream_schedule.beta_features.is_enabled", return_value=True
    ), patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse), patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.stream_schedule._start_schedule_publish_auth",
        new=AsyncMock(return_value=ConversationHandler.END),
    ) as auth:
        await start_stream_schedule(update, ctx)
        cap.assert_turn("stream_schedule_mode")
        update, _query = _cb_update(_FREE_UID, "stream_sched:mode:skip_today", cap)
        cap.wrap(bot)
        state = await stream_schedule_mode_callback(update, ctx)
    auth.assert_awaited()
    assert state == ConversationHandler.END
    assert _pending_schedule_skip_today(application)[_FREE_UID] == {
        "action": "skip_today"
    }

    # Without TZ — prompt timezone first (resume skip_today), still escapable.
    other = _FREE_UID + 42
    db.upsert_user(other)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)

    async def _pulse_tz(bot, chat_id, lang, *, back=True):
        cap.note_pulse()

    update = _msg_update(other, btn("create_schedule", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.stream_schedule.beta_features.is_enabled", return_value=True
    ), patch("handlers.stream_schedule._pulse_wizard_keyboard", new=_pulse_tz), patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await start_stream_schedule(update, ctx)
        update, _query = _cb_update(other, "stream_sched:mode:skip_today", cap)
        cap.wrap(bot)
        state = await stream_schedule_mode_callback(update, ctx)

    assert state == _sched_states()["STREAM_SCHEDULE_TZ"]
    assert ctx.user_data.get("stream_schedule_tz_resume") == "skip_today"
    cap.assert_turn("stream_schedule_tz_for_skip_today")


async def _scenario_inline_nav_panels(db) -> None:
    """Nested nav panels stay inline (Bot settings / Auth / Partner / Broadcast)."""
    from bot import open_admin_menu
    from handlers.broadcast import on_menu_broadcast, open_broadcast_menu
    from handlers.partner import on_menu_partner, open_partner_menu
    from handlers.settings import (
        on_menu_auth,
        on_menu_bot_settings,
        open_bot_settings_menu,
        open_settings_menu,
    )

    def _inline_cbs(cap: _BotCapture) -> list[str]:
        return [
            b.callback_data or ""
            for m in cap.markups
            if getattr(m, "inline_keyboard", None)
            for row in m.inline_keyboard
            for b in row
        ]

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    await open_settings_menu(update, ctx)
    assert "menu_settings:bot_settings" in _inline_cbs(cap)
    _assert_no_submenu_sticky(cap.markups, user_id=_FREE_UID)
    cap.assert_turn("inline_nav_settings")

    update = _msg_update(_FREE_UID, btn("bot_settings", "ru"), cap)
    await open_bot_settings_menu(update, ctx)
    cbs = _inline_cbs(cap)
    assert "menu_bot_settings:auth_tokens" in cbs
    assert "menu_bot_settings:language" in cbs
    assert "menu_bot_settings:ignored_words" in cbs
    assert "menu_bot_settings:team" in cbs
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("inline_nav_bot_settings")

    update, query = _cb_update(_FREE_UID, "menu_bot_settings:auth_tokens", cap)
    await on_menu_bot_settings(update, ctx)
    assert "menu_auth:revoke_twitch" in _inline_cbs(cap)
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("inline_nav_auth")

    update, query = _cb_update(_FREE_UID, "menu_auth:back", cap)
    await on_menu_auth(update, ctx)
    assert "menu_bot_settings:auth_tokens" in _inline_cbs(cap)
    cap.assert_turn("inline_nav_auth_back")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_FREE_UID, btn("partner", "ru"), cap)
    await open_partner_menu(update, ctx)
    assert "menu_partner:stats" in _inline_cbs(cap)
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    update, query = _cb_update(_FREE_UID, "menu_partner:back", cap)
    with patch("handlers.partner._partner_enabled", return_value=True), patch(
        "handlers.partner.open_partner_menu", new=open_partner_menu
    ):
        await on_menu_partner(update, ctx)
    assert any(
        (b.callback_data or "").startswith("menu_settings:")
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ) or any(getattr(m, "inline_keyboard", None) for m in cap.markups)
    cap.assert_turn("inline_nav_partner")

    db.upsert_user(_ADMIN_UID)
    db.set_user_locale(_ADMIN_UID, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_ADMIN_UID, btn("admin", "ru"), cap)
    with patch("bot._is_admin", return_value=True):
        await open_admin_menu(update, ctx)
    assert "menu_admin:broadcast" in _inline_cbs(cap)
    _assert_no_submenu_sticky(cap.markups, user_id=_ADMIN_UID)

    update = _msg_update(_ADMIN_UID, btn("broadcast", "ru"), cap)
    with patch("handlers.broadcast._can_use_admin_tools", return_value=True):
        await open_broadcast_menu(update, ctx)
    cbs = _inline_cbs(cap)
    assert "menu_broadcast:broadcast_new" in cbs
    assert "menu_broadcast:scheduled_broadcasts" in cbs
    _assert_no_submenu_sticky(cap.markups, user_id=_ADMIN_UID)

    update, query = _cb_update(_ADMIN_UID, "menu_broadcast:back", cap)
    with patch("handlers.broadcast._can_use_admin_tools", return_value=True):
        await on_menu_broadcast(update, ctx)
    assert "menu_admin:broadcast" in _inline_cbs(cap)
    cap.assert_turn("inline_nav_broadcast")


async def _scenario_bot_settings_topics(db) -> None:
    """§8 — Settings → Bot settings → Topic support (checkbox + delete ask)."""
    from handlers.settings import (
        on_topics_delete_choice,
        on_topics_toggle,
        open_bot_settings_menu,
        open_settings_menu,
        open_topics_support_menu,
    )

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
    db.set_topics_enabled(_FREE_UID, True)
    db.set_user_topic_thread(_FREE_UID, "live", 42)

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    cap.assert_turn("settings_open_for_bot_settings")

    update = _msg_update(_FREE_UID, btn("bot_settings", "ru"), cap)
    await open_bot_settings_menu(update, ctx)
    inline_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "topics:toggle" not in inline_cbs
    inline_texts = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert btn("ignored_words", "ru") in inline_texts
    assert btn("language", "ru") in inline_texts
    assert btn("auth_tokens", "ru") in inline_texts
    assert btn("topics_support", "ru") in inline_texts
    assert btn("default_alert_settings", "ru") in inline_texts
    assert btn("team_work", "ru") in inline_texts
    assert btn("back_settings", "ru") in inline_texts
    assert "menu_bot_settings:topics_support" in inline_cbs
    assert "menu_bot_settings:team" in inline_cbs
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("bot_settings_menu")

    update = _msg_update(_FREE_UID, btn("topics_support", "ru"), cap)
    await open_topics_support_menu(update, ctx)
    inline_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "topics:toggle" in inline_cbs
    cap.assert_turn("bot_settings_topics")

    # Disable with stored topics → ask to delete Telegram topics (like streamer).
    update, query = _cb_update(_FREE_UID, "topics:toggle", cap)
    await on_topics_toggle(update, ctx)
    assert db.is_topics_enabled(_FREE_UID) is True  # still on until yes/no
    ask_text = query.edit_message_text.await_args.args[0]
    assert ask_text == t("topics_support_delete_ask", "ru")
    ask_cbs = [
        b.callback_data or ""
        for row in query.edit_message_text.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard
        for b in row
    ]
    assert ask_cbs == ["topics:delete_yes", "topics:delete_no"]
    cap.assert_turn("bot_settings_topics_delete_ask")

    update, query = _cb_update(_FREE_UID, "topics:delete_no", cap)
    await on_topics_delete_choice(update, ctx)
    assert db.is_topics_enabled(_FREE_UID) is False
    assert db.get_user_topic_thread(_FREE_UID, "live") == 42  # kept
    off_text = query.edit_message_text.await_args.args[0]
    assert off_text == t("topics_support_off", "ru")
    off_cbs = [
        b.callback_data or ""
        for row in query.edit_message_text.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard
        for b in row
    ]
    assert "topics:toggle" in off_cbs
    assert "menu_bot_settings:show" in off_cbs
    cap.assert_turn("bot_settings_topics_delete_no")

    # Re-enable path seeds topics; disable again and choose delete_yes.
    db.set_topics_enabled(_FREE_UID, True)
    update, query = _cb_update(_FREE_UID, "topics:toggle", cap)
    await on_topics_toggle(update, ctx)
    cap.assert_turn("bot_settings_topics_delete_ask_again")
    bot.delete_forum_topic = AsyncMock()
    update, query = _cb_update(_FREE_UID, "topics:delete_yes", cap)
    await on_topics_delete_choice(update, ctx)
    assert db.is_topics_enabled(_FREE_UID) is False
    assert db.get_user_topic_thread(_FREE_UID, "live") is None
    deleted_text = query.edit_message_text.await_args.args[0]
    assert deleted_text == t("topics_support_off_deleted", "ru")
    bot.delete_forum_topic.assert_awaited()
    cap.assert_turn("bot_settings_topics_delete_yes")


async def _scenario_bot_settings_team_work(db) -> None:
    """§8 — Settings → Bot settings → Team work (chat list + publisher delete)."""
    from handlers.chat_team import on_chat_team_callback, open_chat_team_menu
    from handlers.settings import on_menu_bot_settings, open_bot_settings_menu
    from telegram.constants import ChatMemberStatus, ChatType

    empty_uid = _FREE_UID + 880
    db.upsert_user(empty_uid)
    db.set_user_locale(empty_uid, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(empty_uid, btn("team_work", "ru"), cap)
    await open_chat_team_menu(update, ctx)
    empty_text = "\n".join(cap.texts)
    assert t("chat_team_intro", "ru") in empty_text
    assert t("chat_team_need_sub", "ru") in empty_text
    empty_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "chat_team:new" in empty_cbs
    assert "menu_bot_settings:show" in empty_cbs
    cap.assert_turn("bot_settings_team_empty")

    uid = _FREE_UID + 881
    chat_id = -100555666881
    publisher_id = 4242881
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    db.add_subscription(
        owner_id=uid,
        twitch_username="teamwork",
        twitch_user_id="9881",
        message_template="{username} live",
        dest_type="channel",
        chat_id=chat_id,
        thread_id=None,
        notify_on_live=True,
        notify_on_end=False,
    )

    async def _get_chat(cid):
        if int(cid) == chat_id:
            return SimpleNamespace(
                id=chat_id,
                type=ChatType.CHANNEL,
                title="Team Chat",
                username=None,
                full_name=None,
                first_name=None,
                last_name=None,
            )
        return SimpleNamespace(
            id=int(cid),
            type=ChatType.PRIVATE,
            title=None,
            username="pubuser",
            full_name="Pub User",
            first_name="Pub",
            last_name="User",
        )

    async def _get_member(cid, user_id):
        status = (
            ChatMemberStatus.ADMINISTRATOR
            if int(user_id) == uid
            else ChatMemberStatus.MEMBER
        )
        return SimpleNamespace(status=status)

    application, bot = _app(db)
    bot.get_chat = AsyncMock(side_effect=_get_chat)
    bot.get_chat_member = AsyncMock(side_effect=_get_member)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)

    update = _msg_update(uid, btn("bot_settings", "ru"), cap)
    await open_bot_settings_menu(update, ctx)
    cap.assert_turn("bot_settings_before_team")

    update, query = _cb_update(uid, "menu_bot_settings:team", cap)
    await on_chat_team_callback(update, ctx)
    pick_call = query.edit_message_text.await_args
    pick_text = str(pick_call.args[0] if pick_call.args else pick_call.kwargs.get("text") or "")
    assert t("chat_team_pick_chat", "ru") in pick_text
    pick_markup = pick_call.kwargs["reply_markup"]
    pick_cbs = [
        b.callback_data or ""
        for row in pick_markup.inline_keyboard
        for b in row
    ]
    assert f"chat_team:chat:{chat_id}" in pick_cbs
    cap.assert_turn("bot_settings_team_pick_chat")

    update, query = _cb_update(uid, f"chat_team:chat:{chat_id}", cap)
    await on_chat_team_callback(update, ctx)
    prompt_call = query.edit_message_text.await_args
    prompt_text = str(
        prompt_call.args[0] if prompt_call.args else prompt_call.kwargs.get("text") or ""
    )
    assert t("chat_team_user_prompt", "ru") in prompt_text
    cap.assert_turn("bot_settings_team_user_prompt")

    db.add_chat_publisher(chat_id, publisher_id, uid)
    update, query = _cb_update(uid, f"chat_team:chat:{chat_id}", cap)
    await on_chat_team_callback(update, ctx)
    users_call = query.edit_message_text.await_args
    users_text = str(
        users_call.args[0] if users_call.args else users_call.kwargs.get("text") or ""
    )
    assert t("chat_team_user_delete_hint", "ru") in users_text
    users_markup = users_call.kwargs["reply_markup"]
    user_cbs = [
        b.callback_data or ""
        for row in users_markup.inline_keyboard
        for b in row
    ]
    user_labels = [b.text for row in users_markup.inline_keyboard for b in row]
    assert f"chat_team:del:{chat_id}:{publisher_id}" in user_cbs
    assert any(label.startswith("🗑 ") and "pubuser" in label for label in user_labels)
    cap.assert_turn("bot_settings_team_user_list")

    update, query = _cb_update(uid, f"chat_team:del:{chat_id}:{publisher_id}", cap)
    await on_chat_team_callback(update, ctx)
    assert db.is_chat_publisher(chat_id, publisher_id) is False
    cap.assert_turn("bot_settings_team_user_deleted")

    update, query = _cb_update(uid, "chat_team:chats", cap)
    await on_chat_team_callback(update, ctx)
    cap.assert_turn("bot_settings_team_back_chats")

    update, query = _cb_update(uid, "menu_bot_settings:show", cap)
    await on_menu_bot_settings(update, ctx)
    cap.assert_turn("bot_settings_team_back_bot")


async def _scenario_topics_menu_from_live_topic(db) -> None:
    """§8 — Прочее / Настройки / Админка from Эфир must update keyboard in General."""
    from datetime import datetime, timezone

    from bot import open_admin_menu
    from dm_topics import install_private_ui_to_general
    from handlers.settings import open_other_menu, open_settings_menu
    from telegram import Chat, Message, User
    from telegram.constants import ChatType

    install_private_ui_to_general()
    db.upsert_user(_FREE_UID)
    db.upsert_user(_ADMIN_UID)
    db.set_user_locale(_FREE_UID, "ru")
    db.set_user_locale(_ADMIN_UID, "ru")

    def _assert_general_sends(bot: AsyncMock) -> None:
        assert bot.send_message.await_count >= 1
        for call in bot.send_message.await_args_list:
            assert "message_thread_id" not in call.kwargs
            assert call.kwargs.get("message_thread_id") is None

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    update.effective_message.is_topic_message = True
    update.effective_message.message_thread_id = 99
    ctx = _ctx(application)
    await open_other_menu(update, ctx)
    _assert_general_sends(bot)
    assert update.effective_message.reply_text.await_count == 0
    cap.assert_turn("topics_other_from_live")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    update.effective_message.is_topic_message = True
    update.effective_message.message_thread_id = 99
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    _assert_general_sends(bot)
    assert update.effective_message.reply_text.await_count == 0
    cap.assert_turn("topics_settings_from_live")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_ADMIN_UID, btn("admin", "ru"), cap)
    update.effective_message.is_topic_message = True
    update.effective_message.message_thread_id = 99
    ctx = _ctx(application)
    with patch("bot._is_admin", return_value=True), patch(
        "bot.demo_mode.is_active", return_value=False
    ):
        await open_admin_menu(update, ctx)
    _assert_general_sends(bot)
    assert update.effective_message.reply_text.await_count == 0
    cap.assert_turn("topics_admin_from_live")

    # Safety net: raw reply_text from a topic message is rewritten to General.
    bot = AsyncMock()
    live_msg = Message(
        message_id=10,
        date=datetime.now(timezone.utc),
        chat=Chat(id=_FREE_UID, type=ChatType.PRIVATE),
        from_user=User(id=_FREE_UID, first_name="t", is_bot=False),
        text=btn("other", "ru"),
        is_topic_message=True,
        message_thread_id=99,
    )
    live_msg.set_bot(bot)
    await live_msg.reply_text(t("menu_other", "ru"), reply_markup=other_menu("ru"))
    _assert_general_sends(bot)
    assert markup_has_escape_hatch(
        bot.send_message.await_args.kwargs.get("reply_markup")
    )


async def _scenario_settings_extended(db) -> None:
    from bot import open_premium_from_settings
    from handlers.settings import (
        open_bot_settings_menu,
        open_settings_menu,
        open_sys_notifications_menu,
        open_whisper_alerts_menu,
        start_language_change,
    )
    from handlers.subscriptions import open_sync_settings

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    await open_sys_notifications_menu(update, ctx)
    cap.assert_turn("settings_sys_notifications")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("bot_settings", "ru"), cap)
    ctx = _ctx(application)
    await open_bot_settings_menu(update, ctx)
    cap.assert_turn("settings_bot_settings_via_extended")
    update = _msg_update(_FREE_UID, btn("language", "ru"), cap)
    await start_language_change(update, ctx)
    cap.assert_turn("settings_language")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    with patch("handlers.subscriptions.prem.has_feature", new=AsyncMock(return_value=False)):
        await open_sync_settings(update, ctx)
    cap.assert_turn("settings_sync_gate")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    await open_whisper_alerts_menu(update, ctx)
    cap.assert_turn("settings_whispers")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    with patch("premium_handlers.open_premium_menu", new=AsyncMock()) as prem_open:
        await open_premium_from_settings(update, ctx)
        prem_open.assert_awaited()
    cap.assert_turn("settings_premium_open")


async def _scenario_settings_stream_defaults(db) -> None:
    """§8 — Bot settings → default stream alert editor (Save / Cancel)."""
    from handlers.settings import open_bot_settings_menu, open_settings_menu
    from handlers.stream_defaults import on_defedit_callback, open_stream_defaults_editor

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("settings", "ru"), cap)
    ctx = _ctx(application)
    await open_settings_menu(update, ctx)
    cap.assert_turn("settings_open_for_defaults")

    update = _msg_update(_FREE_UID, btn("bot_settings", "ru"), cap)
    await open_bot_settings_menu(update, ctx)
    inline_texts = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert btn("default_alert_settings", "ru") in inline_texts
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("settings_bot_settings_for_defaults")

    update = _msg_update(_FREE_UID, btn("default_alert_settings", "ru"), cap)
    await open_stream_defaults_editor(update, ctx)
    editor_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "defedit:0:save" in editor_cbs
    assert "defedit:0:cancel" in editor_cbs
    cap.assert_turn("settings_stream_defaults_editor")
    assert ctx.user_data.get("editing_defaults") is True

    update, query = _cb_update(_FREE_UID, "defedit:0:cancel", cap)
    query.answer = AsyncMock()
    await on_defedit_callback(update, ctx)
    back_texts = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert btn("back_settings", "ru") in back_texts
    assert btn("default_alert_settings", "ru") in back_texts
    assert not any(getattr(m, "keyboard", None) for m in cap.markups)
    cap.assert_turn("settings_stream_defaults_cancel")
    assert "editing_defaults" not in ctx.user_data


async def _scenario_settings_stream_defaults_template(db) -> None:
    """§8 — Defaults editor: template prompt + text save notifies and returns."""
    from telegram.ext import ConversationHandler

    from bot import receive_edit_template
    from handlers.stream_defaults import on_defedit_callback, open_stream_defaults_editor
    from i18n import t

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    db.upsert_user(_FREE_UID)

    update = _msg_update(_FREE_UID, btn("default_alert_settings", "ru"), cap)
    await open_stream_defaults_editor(update, ctx)
    cap.assert_turn("settings_stream_defaults_template_open")
    assert ctx.user_data.get("editing_defaults") is True

    update, query = _cb_update(_FREE_UID, "defedit:0:template", cap)
    query.answer = AsyncMock()
    state = await on_defedit_callback(update, ctx)
    assert ctx.user_data.get("edit_sub_id") == 0
    assert ctx.user_data.get("editing_defaults") is True
    # EDIT_TEMPLATE constant from bot; numeric state still leaves cancel on strip_name.
    assert state != ConversationHandler.END
    cap.assert_turn("settings_stream_defaults_template_prompt")

    tmpl = "Defaults live {username} — {game}"
    update = _msg_update(_FREE_UID, tmpl, cap)
    update.effective_message.link_preview_options = None
    with patch("bot._offer_template_typo_fix", new=AsyncMock(return_value=False)):
        state = await receive_edit_template(update, ctx)
    assert state == ConversationHandler.END
    draft = ctx.user_data.get("stream_defaults_draft") or {}
    assert draft.get("message_template") == tmpl
    assert ctx.user_data.get("editing_defaults") is True
    saved_note = t("stream_defaults_field_saved", "ru")
    assert any(
        c.args and len(c.args) > 1 and saved_note in str(c.args[1])
        for c in bot.send_message.await_args_list
    ), "expected stream_defaults_field_saved after template text"
    # Editor re-shown with Save / Cancel.
    editor_cbs = [
        b.callback_data or ""
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "defedit:0:save" in editor_cbs
    assert "defedit:0:cancel" in editor_cbs
    cap.assert_turn("settings_stream_defaults_template_saved")


async def _scenario_follow_monitor(db) -> None:
    """§1.4 Follow/Unfollow screen: enable + lists + search (escape hatch via menu)."""
    from handlers.follow_monitor import (
        BETA_FEATURE_ID,
        FEATURE_ID,
        open_follow_monitor_menu,
    )
    from handlers.settings import open_other_menu

    db.set_beta_enrollment(_FREE_UID, BETA_FEATURE_ID, True)
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    ctx = _ctx(application)
    await open_other_menu(update, ctx)
    # Without Premium: screen still opens; monitoring stays off.
    update = _msg_update(_FREE_UID, btn("follow_monitor", "ru"), cap)
    with patch(
        "handlers.follow_monitor.prem.has_feature",
        new=AsyncMock(return_value=False),
    ):
        await open_follow_monitor_menu(update, ctx)
    labels_free = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any("мониторинг" in (x or "").lower() for x in labels_free)
    assert any("Поиск" in (x or "") or "Search" in (x or "") for x in labels_free)
    assert not any("Оповещать" in (x or "") for x in labels_free)
    cap.assert_turn("other_follow_monitor_free")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    ctx = _ctx(application)
    await open_other_menu(update, ctx)
    update = _msg_update(_FREE_UID, btn("follow_monitor", "ru"), cap)
    with patch(
        "handlers.follow_monitor.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await open_follow_monitor_menu(update, ctx)
    labels = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any("мониторинг" in (x or "").lower() for x in labels)
    assert any("Follow" in (x or "") for x in labels)
    assert any("Поиск" in (x or "") or "Search" in (x or "") for x in labels)
    assert not any("Оповещать" in (x or "") for x in labels)
    cap.assert_turn("other_follow_monitor")

    db.upsert_follow_monitor(
        _FREE_UID,
        enabled=True,
        twitch_user_id="tw",
        twitch_login="streamer",
        refresh_token="rt",
        next_sync_at="2026-01-01T00:00:00+00:00",
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    ctx = _ctx(application)
    await open_other_menu(update, ctx)
    update = _msg_update(_FREE_UID, btn("follow_monitor", "ru"), cap)
    with patch(
        "handlers.follow_monitor.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await open_follow_monitor_menu(update, ctx)
    labels_on = [
        b.text
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert any("Live оповещения" in (x or "") for x in labels_on)
    assert any("Оповещать о новых Follow" in (x or "") for x in labels_on)
    assert any("Оповещать о новых Unfollow" in (x or "") for x in labels_on)
    callbacks_on = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "follow_monitor:list:new" in callbacks_on
    assert "follow_monitor:list:new_unfollow" in callbacks_on
    assert "follow_monitor:list:unfollow" in callbacks_on
    assert any("новых Unfollow" in (x or "") for x in labels_on)
    cap.assert_turn("other_follow_monitor_enabled")
    _ = FEATURE_ID


async def _scenario_follow_monitor_live(db) -> None:
    """§1.4 Follow/Unfollow: Live alerts checkbox under Enable monitoring."""
    from handlers.follow_monitor import (
        BETA_FEATURE_ID,
        on_follow_monitor_notify_toggle,
        open_follow_monitor_menu,
    )
    from handlers.settings import open_other_menu

    db.set_beta_enrollment(_FREE_UID, BETA_FEATURE_ID, True)
    db.upsert_follow_monitor(
        _FREE_UID,
        enabled=True,
        twitch_user_id="tw",
        twitch_login="streamer",
        refresh_token="rt",
        next_sync_at="2026-01-01T00:00:00+00:00",
    )
    db.set_follow_monitor_notify(_FREE_UID, notify_live=False)

    def _enable_live(db_, twitch, owner_id, *, twitch_user_id):
        db_.set_follow_monitor_eventsub_id(owner_id, "es-live")
        return "es-live"

    def _drop_live(db_, twitch, owner_id):
        db_.set_follow_monitor_eventsub_id(owner_id, "")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    await open_other_menu(update, ctx)
    update = _msg_update(_FREE_UID, btn("follow_monitor", "ru"), cap)
    with patch(
        "handlers.follow_monitor.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await open_follow_monitor_menu(update, ctx)
    rows = []
    for m in cap.markups:
        kb = getattr(m, "inline_keyboard", None)
        if kb:
            rows = kb
    assert rows, "follow monitor keyboard missing"
    assert "мониторинг" in (rows[0][0].text or "").lower()
    assert rows[1][0].callback_data == "follow_monitor:notify:live"
    assert "Live оповещения" in (rows[1][0].text or "")
    assert "⬜️" in (rows[1][0].text or "")
    cap.assert_turn("other_follow_monitor_live_off")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    await open_other_menu(update, ctx)
    update, _query = _cb_update(_FREE_UID, "follow_monitor:notify:live", cap)
    with (
        patch(
            "handlers.follow_monitor.prem.has_feature",
            new=AsyncMock(return_value=True),
        ),
        patch("handlers.follow_monitor._eventsub_ready", return_value=True),
        patch(
            "handlers.follow_monitor.enable_follow_live_eventsub",
            side_effect=_enable_live,
        ),
        patch(
            "handlers.follow_monitor.drop_follow_live_eventsub",
            side_effect=_drop_live,
        ),
    ):
        await on_follow_monitor_notify_toggle(update, ctx)
    assert db.get_follow_monitor(_FREE_UID).notify_live is True
    toggled = []
    for m in cap.markups:
        kb = getattr(m, "inline_keyboard", None)
        if kb:
            toggled = kb
    assert toggled[1][0].callback_data == "follow_monitor:notify:live"
    assert "✅" in (toggled[1][0].text or "")
    cap.assert_turn("other_follow_monitor_live_on")


async def _scenario_vod_proxy(db) -> None:
    """§1.4 Other → Proxy VOD: Premium gate, link prompt, Cancel, ready page."""
    from handlers.vod_proxy import (
        cancel_vod_proxy_callback,
        receive_vod_proxy_link,
        start_vod_proxy,
        _wz,
    )
    from i18n import other_menu_inline
    from telegram.ext import ConversationHandler

    # Static: button present in Other panels (inline + new-sub Other).
    assert any(
        (b.callback_data or "") == "menu_other:vod_proxy"
        for row in other_menu_inline("ru").inline_keyboard
        for b in row
    )
    assert any(
        (b.callback_data or "") == "new_sub_other:vod_proxy"
        for row in new_sub_other_keyboard("ru").inline_keyboard
        for b in row
    )
    assert btn("vod_proxy", "ru") in [
        b.text for row in other_menu("ru").keyboard for b in row
    ]

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    # Without Premium: premium screen, conversation ends.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("vod_proxy", "ru"), cap)
    ctx = _ctx(application)
    with (
        patch(
            "handlers.vod_proxy.prem.has_feature",
            new=AsyncMock(return_value=False),
        ),
        patch("premium_handlers.send_premium_screen", new=AsyncMock()) as upsell,
    ):
        state = await start_vod_proxy(update, ctx)
    assert state == ConversationHandler.END
    upsell.assert_awaited()
    assert upsell.await_args.kwargs.get("feature") == "vod_proxy"

    # Entitled: prompt with Cancel, then a bad link keeps the state.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("vod_proxy", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.vod_proxy.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        state = await start_vod_proxy(update, ctx)
    assert state == _wz()["VOD_PROXY_LINK"]
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.callback_data or "") == "vod_proxy:cancel"
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("other_vod_proxy_prompt")

    update = _msg_update(_FREE_UID, "не ссылка", cap)
    state = await receive_vod_proxy_link(update, ctx)
    assert state == _wz()["VOD_PROXY_LINK"]
    cap.assert_turn("other_vod_proxy_invalid_link")

    # Valid public VOD: ready message with the signed 24h page URL.
    info = {
        "vod_id": "2925935344",
        "title": "Test VOD",
        "login": "kinomaks",
        "display_name": "Kinomaks",
        "duration_sec": 3661,
    }
    update = _msg_update(
        _FREE_UID, "https://www.twitch.tv/videos/2925935344", cap
    )
    with (
        patch(
            "handlers.vod_proxy.prem.has_feature",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "handlers.vod_proxy.vod_proxy.validate_vod", return_value=info
        ),
        patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"),
    ):
        state = await receive_vod_proxy_link(update, ctx)
    assert state == ConversationHandler.END
    ready_texts = [
        str(c.args[0]) if c.args else ""
        for c in update.effective_message.reply_text.await_args_list
    ]
    assert any("/vod/p/" in txt for txt in ready_texts)
    assert any(
        getattr(m, "inline_keyboard", None)
        and any(
            (b.url or "").startswith("https://twitchbot.games/vod/p/")
            for row in m.inline_keyboard
            for b in row
        )
        for m in cap.markups
    )
    cap.assert_turn("other_vod_proxy_ready")

    # Reopening the screen lists the still-active generated link.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("vod_proxy", "ru"), cap)
    ctx = _ctx(application)
    with (
        patch(
            "handlers.vod_proxy.prem.has_feature",
            new=AsyncMock(return_value=True),
        ),
        patch("config.PUBLIC_BASE_URL", "https://twitchbot.games"),
    ):
        state = await start_vod_proxy(update, ctx)
    assert state == _wz()["VOD_PROXY_LINK"]
    prompt_texts = [
        c.args[1] if len(c.args) > 1 else c.kwargs.get("text")
        for c in bot.send_message.await_args_list
    ]
    assert any(
        "Сгенерированные ссылки:" in str(txt)
        and "Test VOD" in str(txt)
        and "/vod/p/" in str(txt)
        for txt in prompt_texts
    ), prompt_texts
    cap.assert_turn("other_vod_proxy_prompt_with_links")

    # Cancel exits to the main menu.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    update, query = _cb_update(_FREE_UID, "vod_proxy:cancel", cap)
    update.effective_message = query.message
    state = await cancel_vod_proxy_callback(update, ctx)
    assert state == ConversationHandler.END
    cap.assert_turn("other_vod_proxy_cancel")


async def _scenario_ai_clips(db) -> None:
    """§1.4 Other → AI clips: Premium gate and VOD pick Cancel escape."""
    from handlers.ai_clips import (
        FEATURE_ID,
        on_ai_clips_callback,
        start_ai_clips,
    )
    from handlers.settings import open_other_menu

    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("other", "ru"), cap)
    ctx = _ctx(application)
    await open_other_menu(update, ctx)
    cap.assert_turn("open_other_menu_ai_clips")

    # Without Premium: soft stop + premium screen + other_menu escape.
    update = _msg_update(_FREE_UID, btn("ai_clips", "ru"), cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=False),
    ):
        with patch(
            "premium_handlers.send_premium_screen",
            new=AsyncMock(),
        ):
            await start_ai_clips(update, ctx)
    texts = [
        str(c.args[1]) if len(c.args) > 1 else ""
        for c in bot.send_message.await_args_list
    ]
    assert any("Premium" in (t or "") or "premium" in (t or "").lower() for t in texts)
    cap.assert_turn("other_ai_clips_premium_required")

    twitch = MagicMock()
    twitch.refresh_user_token.return_value = {
        "access_token": "access",
        "refresh_token": "refresh",
    }
    twitch.token_has_scope.return_value = True
    twitch.get_videos_by_user.return_value = [
        {
            "id": str(1000 + i),
            "title": f"Test VOD {i}",
            "duration": "1h0m0s",
            "stream_id": f"sid-{1000 + i}",
        }
        for i in range(1, 12)
    ]
    twitch.get_live_streams.return_value = {}
    db.upsert_twitch_sync(
        _FREE_UID,
        twitch_user_id="42",
        refresh_token="rt",
        period_days=7,
        next_sync_at="2099-01-01T00:00:00+00:00",
    )
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("ai_clips", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        with patch("handlers.ai_clips.ai_clips_ready", return_value=True):
            await start_ai_clips(update, ctx)
    callbacks = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:cancel" in callbacks
    assert "ai_clips:auto" in callbacks
    assert "ai_clips:compile" in callbacks
    assert any((c or "").startswith("ai_clips:vod:") for c in callbacks)
    assert "ai_clips:page:1" in callbacks
    assert sum(1 for c in callbacks if (c or "").startswith("ai_clips:vod:")) == 5
    cap.assert_turn("other_ai_clips_pick_vod")

    # Compile period picker: Cancel / Back escape hatches.
    update, query = _cb_update(_FREE_UID, "ai_clips:compile", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        with patch(
            "handlers.ai_clips.clip_compilation_ready",
            return_value=True,
        ):
            await on_ai_clips_callback(update, ctx)
    callbacks_compile = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:compile_period:24h" in callbacks_compile
    assert "ai_clips:compile_period:7d" in callbacks_compile
    assert "ai_clips:compile_period:30d" in callbacks_compile
    assert "ai_clips:cancel" in callbacks_compile
    assert "ai_clips:back" in callbacks_compile
    cap.assert_turn("other_ai_clips_compile_period")

    update, query = _cb_update(_FREE_UID, "ai_clips:back", cap)
    await on_ai_clips_callback(update, ctx)
    callbacks_compile_back = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:compile" in callbacks_compile_back
    assert any((c or "").startswith("ai_clips:vod:") for c in callbacks_compile_back)
    cap.assert_turn("other_ai_clips_compile_back")

    update, query = _cb_update(_FREE_UID, "ai_clips:auto", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await on_ai_clips_callback(update, ctx)
    pref = db.get_ai_clips_auto(_FREE_UID)
    assert pref is not None and pref.enabled
    assert pref.last_vod_id == "1001"  # newest archive baseline, no backlog
    callbacks_auto = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:auto" in callbacks_auto
    cap.assert_turn("other_ai_clips_auto_on")

    from handlers.ai_clips import poll_ai_clips_auto

    # Poller no-ops when nothing newer than baseline (and while any job is active).
    poll_ctx = _ctx(application)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        with patch("handlers.ai_clips.ai_clips_ready", return_value=True):
            await poll_ai_clips_auto(poll_ctx)
    assert db.count_active_ai_clips_jobs() == 0
    assert db.get_ai_clips_auto(_FREE_UID).last_vod_id == "1001"

    # While live, the new archive matching stream_id must not be enqueued.
    twitch.get_videos_by_user.return_value = [
        {
            "id": "2001",
            "title": "Live now",
            "duration": "5m0s",
            "stream_id": "live-sid",
        },
        {
            "id": "1001",
            "title": "Test VOD 1",
            "duration": "1h0m0s",
            "stream_id": "sid-1001",
        },
    ]
    twitch.get_live_streams.return_value = {"42": {"id": "live-sid"}}
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        with patch("handlers.ai_clips.ai_clips_ready", return_value=True):
            with patch(
                "handlers.ai_clips._run_job",
                new=AsyncMock(),
            ):
                await poll_ai_clips_auto(poll_ctx)
    assert db.count_active_ai_clips_jobs() == 0
    assert db.get_ai_clips_auto(_FREE_UID).last_vod_id == "1001"

    # After the stream ends, the same VOD becomes eligible.
    twitch.get_live_streams.return_value = {}
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        with patch("handlers.ai_clips.ai_clips_ready", return_value=True):
            with patch(
                "handlers.ai_clips._run_job",
                new=AsyncMock(),
            ) as run_job:
                await poll_ai_clips_auto(poll_ctx)
    assert db.count_active_ai_clips_jobs() == 1
    assert db.get_ai_clips_auto(_FREE_UID).last_vod_id == "2001"
    run_job.assert_called_once()
    # Mark done so later picker steps are not blocked by an active job.
    active = db.get_active_ai_clips_job(_FREE_UID)
    assert active is not None and active.vod_id == "2001"
    db.update_ai_clips_job(active.id, status="done", progress_pct=100)

    update, query = _cb_update(_FREE_UID, "ai_clips:page:1", cap)
    await on_ai_clips_callback(update, ctx)
    callbacks_p1 = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:page:0" in callbacks_p1
    cap.assert_turn("other_ai_clips_page")

    update, query = _cb_update(_FREE_UID, "ai_clips:cancel", cap)
    await on_ai_clips_callback(update, ctx)
    cap.assert_turn("other_ai_clips_cancel")

    # Re-open picker; clicking a VOD that already has a done job shows live clip list.
    application, bot = _app(db, twitch=twitch)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(_FREE_UID, btn("ai_clips", "ru"), cap)
    ctx = _ctx(application)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        with patch("handlers.ai_clips.ai_clips_ready", return_value=True):
            await start_ai_clips(update, ctx)
    jid = db.create_ai_clips_job(
        _FREE_UID, vod_id="1001", vod_title="Test VOD 1"
    )
    db.update_ai_clips_job(
        jid,
        status="done",
        clips_json='[{"clip_id":"botClip","url":"https://clips.twitch.tv/botClip","vod_offset":60}]',
        progress_pct=100,
    )
    twitch.get_clips_by_ids.return_value = [
        {
            "id": "botClip",
            "url": "https://clips.twitch.tv/botClip",
            # Create Clip From VOD often omits video_id / vod_offset for a while.
            "video_id": "",
            "vod_offset": None,
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    twitch.get_clips_for_video.return_value = [
        {
            "id": "userClip",
            "url": "https://clips.twitch.tv/userClip",
            "video_id": "1001",
            "vod_offset": 90,
            "created_at": "2026-01-01T01:00:00Z",
        },
    ]
    update, query = _cb_update(_FREE_UID, "ai_clips:vod:1001", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await on_ai_clips_callback(update, ctx)
    edited = " ".join(
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in query.edit_message_text.await_args_list
    )
    assert "userClip" in edited and "botClip" in edited
    # Stored end=60 → start 0:00:30 (not 0:00:00 from Helix null).
    assert "0:00:30" in edited
    assert "0:00:00" not in edited
    assert "ai_clips:rerun:1001" in [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    cap.assert_turn("other_ai_clips_existing_list")

    # >5 Helix clips → 5 per page with clips_page nav.
    many = [
        {
            "id": f"c{i}",
            "url": f"https://clips.twitch.tv/c{i}",
            "video_id": "1001",
            "vod_offset": i * 10,
            "created_at": f"2026-01-01T00:0{i}:00Z",
        }
        for i in range(1, 7)
    ]
    twitch.get_clips_by_ids.return_value = []
    twitch.get_clips_for_video.return_value = many
    update, query = _cb_update(_FREE_UID, "ai_clips:vod:1001", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await on_ai_clips_callback(update, ctx)
    page0 = " ".join(
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in query.edit_message_text.await_args_list
    )
    assert "c1" in page0 and "c5" in page0 and "c6" not in page0
    assert "— 6:" in page0
    callbacks_clips = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:clips_page:1" in callbacks_clips
    cap.assert_turn("other_ai_clips_clips_page0")

    update, query = _cb_update(_FREE_UID, "ai_clips:clips_page:1", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await on_ai_clips_callback(update, ctx)
    page1 = " ".join(
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in query.edit_message_text.await_args_list
    )
    assert "c6" in page1 and "c1" not in page1
    assert "6." in page1
    callbacks_clips1 = [
        b.callback_data
        for m in cap.markups
        if getattr(m, "inline_keyboard", None)
        for row in m.inline_keyboard
        for b in row
    ]
    assert "ai_clips:clips_page:0" in callbacks_clips1
    cap.assert_turn("other_ai_clips_clips_page1")

    # Clips deleted on Twitch must not reappear from the stored job payload.
    twitch.get_clips_by_ids.return_value = []
    twitch.get_clips_for_video.return_value = []
    update, query = _cb_update(_FREE_UID, "ai_clips:vod:1001", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        await on_ai_clips_callback(update, ctx)
    edited_gone = " ".join(
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in query.edit_message_text.await_args_list
    )
    assert "botClip" not in edited_gone and "userClip" not in edited_gone
    assert edited_gone.strip() == t("ai_clips_existing_empty", "ru")
    cap.assert_turn("other_ai_clips_existing_deleted")

    # Another owner's active job must not block enqueue — working notice, not busy.
    other_uid = _FREE_UID + 77
    db.upsert_user(other_uid)
    busy_id = db.create_ai_clips_job(other_uid, vod_id="9999", vod_title="Busy")
    db.update_ai_clips_job(busy_id, status="analyzing", progress_pct=10)
    before_n = db.count_active_ai_clips_jobs()
    assert before_n >= 1
    ctx.user_data["ai_clips_videos"] = [
        {
            "id": "3001",
            "title": "Queued VOD",
            "duration": "1h0m0s",
            "stream_id": "sid-3001",
        }
    ]
    update, query = _cb_update(_FREE_UID, "ai_clips:vod:3001", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.ai_clips._run_job",
        new=AsyncMock(),
    ):
        await on_ai_clips_callback(update, ctx)
    assert db.count_active_ai_clips_jobs() == before_n + 1
    queued = db.get_active_ai_clips_job(_FREE_UID)
    assert queued is not None and queued.vod_id == "3001" and queued.status == "queued"
    working = " ".join(
        str(c.args[0]) if c.args else str(c.kwargs.get("text") or "")
        for c in query.edit_message_text.await_args_list
    )
    assert "Queued VOD" in working
    assert "Подождите" not in working

    # Same VOD cannot start a second generation while the first is active.
    ctx.user_data["ai_clips_videos"] = [
        {
            "id": "3001",
            "title": "Queued VOD",
            "duration": "1h0m0s",
            "stream_id": "sid-3001",
        },
        {
            "id": "3002",
            "title": "Second VOD",
            "duration": "1h0m0s",
            "stream_id": "sid-3002",
        },
    ]
    before_same = db.count_active_ai_clips_jobs()
    update, query = _cb_update(_FREE_UID, "ai_clips:vod:3001", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.ai_clips._run_job",
        new=AsyncMock(),
    ):
        await on_ai_clips_callback(update, ctx)
    assert db.count_active_ai_clips_jobs() == before_same
    query.answer.assert_awaited()
    busy_kwargs = query.answer.await_args.kwargs
    busy_text = (
        query.answer.await_args.args[0]
        if query.answer.await_args.args
        else busy_kwargs.get("text")
    )
    assert busy_kwargs.get("show_alert") is True
    assert t("ai_clips_vod_busy", "ru") in str(busy_text or "")

    update, query = _cb_update(_FREE_UID, "ai_clips:vod:3002", cap)
    with patch(
        "handlers.ai_clips.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.ai_clips._run_job",
        new=AsyncMock(),
    ):
        await on_ai_clips_callback(update, ctx)
    assert db.count_active_ai_clips_jobs() == before_same + 1
    listed = db.list_active_ai_clips_jobs(_FREE_UID)
    assert [j.vod_id for j in listed] == ["3001", "3002"]

    update, query = _cb_update(_FREE_UID, "ai_clips:status", cap)
    await on_ai_clips_callback(update, ctx)
    query.answer.assert_awaited()
    status_kwargs = query.answer.await_args.kwargs
    status_text = (
        query.answer.await_args.args[0]
        if query.answer.await_args.args
        else status_kwargs.get("text")
    )
    assert status_kwargs.get("show_alert") is True
    assert "Queued VOD" in str(status_text or "")
    assert "Second VOD" in str(status_text or "")
    _ = FEATURE_ID


async def _scenario_welcome_demo(db) -> None:
    """§1.2 welcome demo after opt-in — Enable/Delete escape on seeded alert."""
    from bot import _ensure_welcome_premium_channel_subscription
    from handlers.subscriptions import on_welcome_demo_delete, on_welcome_demo_enable
    from i18n import welcome_demo_keyboard
    import premium as prem

    uid = _FREE_UID + 21
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    application, bot = _app(db)
    twitch = application.bot_data["twitch"]
    twitch.get_user = MagicMock(
        return_value={"id": "4242", "login": prem.twitch_channel_login() or "marfapr"}
    )
    twitch.get_live_streams = MagicMock(return_value={})

    seeded = await _ensure_welcome_premium_channel_subscription(
        application, bot, uid, "ru", enabled=False
    )
    assert seeded is not None
    sub_id, _channel, enabled = seeded
    assert enabled is False
    markup = welcome_demo_keyboard("ru", sub_id, enabled=False)
    assert markup_has_escape_hatch(markup)
    assert len(markup.inline_keyboard) == 1
    assert len(markup.inline_keyboard[0]) == 2
    assert markup.inline_keyboard[0][0].callback_data == f"welcome_en:{sub_id}"
    assert markup.inline_keyboard[0][1].callback_data == f"welcome_del:{sub_id}"

    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, f"welcome_en:{sub_id}", cap)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.prem.may_enable_subscription_async",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.subscriptions.prem.alert_type_entitled",
        new=AsyncMock(return_value=True),
    ):
        await on_welcome_demo_enable(update, ctx)
    query.edit_message_text.assert_awaited()
    enabled_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert enabled_markup is not None
    assert any(
        (b.callback_data or "").startswith("edit:")
        for row in enabled_markup.inline_keyboard
        for b in row
    )
    sub = db.get_subscription(sub_id, uid)
    assert sub is not None and sub.enabled is True and sub.delay_minutes == 10

    update, query = _cb_update(uid, f"welcome_del:{sub_id}", cap)
    await on_welcome_demo_delete(update, ctx)
    query.edit_message_text.assert_awaited()
    assert db.get_subscription(sub_id, uid) is None
    cap.assert_turn("welcome_demo_deleted")


async def _scenario_welcome_start_ctas(db) -> None:
    """§1.2 welcome Inline — «Новая подписка» → wizard; «Помощь» → Help."""
    from bot import on_welcome_start_help, on_welcome_start_new
    from handlers.wizard import _wz
    from i18n import welcome_start_keyboard
    from telegram.ext import ConversationHandler

    kb = welcome_start_keyboard("ru")
    cbs = {
        b.callback_data
        for row in kb.inline_keyboard
        for b in row
        if b.callback_data
    }
    assert cbs == {"welcome_start:new", "welcome_start:help"}

    uid = _FREE_UID + 23
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    ctx.bot = bot

    update, query = _cb_update(uid, "welcome_start:new", cap)
    state = await on_welcome_start_new(update, ctx)
    query.answer.assert_awaited()
    assert state == _wz()["ALERT_TYPE"]
    assert any(
        markup_has_escape_hatch(m) for m in cap.markups
    ), "wizard alert-type step needs Cancel"
    cap.assert_turn("welcome_start_new")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)
    ctx.bot = bot
    update, query = _cb_update(uid, "welcome_start:help", cap)
    with patch("bot._pulse_reply_keyboard", new=AsyncMock()):
        state = await on_welcome_start_help(update, ctx)
    query.answer.assert_awaited()
    assert state == ConversationHandler.END
    assert any(
        markup_has_escape_hatch(m) for m in cap.markups
    ), "Help screen needs menu / guide escape"
    cap.assert_turn("welcome_start_help")


async def _scenario_welcome_demo_offer(db) -> None:
    """§1.2 deferred demo offer — soft-exit «Не нужно»; accept creates enabled demo."""
    from bot import _send_welcome_bundle
    from handlers.subscriptions import (
        offer_due_welcome_demos,
        on_welcome_demo_offer_no,
        on_welcome_demo_offer_yes,
    )
    from i18n import welcome_demo_offer_keyboard
    import premium as prem

    offer_kb = welcome_demo_offer_keyboard("ru")
    assert markup_has_escape_hatch(offer_kb)
    cbs = {
        b.callback_data
        for row in offer_kb.inline_keyboard
        for b in row
        if b.callback_data
    }
    assert cbs == {"welcome_offer:yes", "welcome_offer:new", "welcome_offer:no"}

    uid = _FREE_UID + 22
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    application, bot = _app(db)
    twitch = application.bot_data["twitch"]
    twitch.get_user = MagicMock(
        return_value={"id": "4242", "login": prem.twitch_channel_login() or "marfapr"}
    )
    twitch.get_live_streams = MagicMock(return_value={})

    cap = _BotCapture()
    cap.wrap(bot)
    with patch("bot.sync_stream_chat_menu_button", new=AsyncMock()), patch(
        "bot._pulse_reply_keyboard", new=AsyncMock()
    ) as pulse:
        await _send_welcome_bundle(
            application, bot, uid, uid, "ru", first_start=True
        )
    assert db.get_subscriptions_by_owner(uid) == []
    assert db.get_welcome_demo_due_at(uid) is not None
    # Welcome bubble with inline CTAs; sticky main menu via pulse.
    assert bot.send_message.await_count == 1
    welcome_kwargs = bot.send_message.await_args.kwargs
    markup = welcome_kwargs.get("reply_markup")
    assert markup is not None
    cbs = {
        b.callback_data
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data
    }
    assert cbs == {"welcome_start:new", "welcome_start:help"}
    pulse.assert_awaited()

    db.set_welcome_demo_due_at(uid, 1)
    bot.send_message.reset_mock()
    cap.markups.clear()
    ctx = _ctx(application)
    ctx.bot = bot
    await offer_due_welcome_demos(ctx)
    assert db.get_welcome_demo_due_at(uid) is None
    assert bot.send_message.await_count == 1
    assert markup_has_escape_hatch(
        bot.send_message.await_args.kwargs.get("reply_markup")
    )

    update, query = _cb_update(uid, "welcome_offer:no", cap)
    db.set_welcome_demo_due_at(uid, 1)
    await on_welcome_demo_offer_no(update, ctx)
    query.edit_message_text.assert_awaited()
    assert db.get_welcome_demo_due_at(uid) is None
    assert db.get_subscriptions_by_owner(uid) == []

    uid_yes = uid + 1
    db.upsert_user(uid_yes)
    db.set_user_locale(uid_yes, "ru")
    update, query = _cb_update(uid_yes, "welcome_offer:yes", cap)
    await on_welcome_demo_offer_yes(update, ctx)
    rows = db.get_subscriptions_by_owner(uid_yes)
    assert len(rows) == 1 and rows[0].enabled is True
    query.edit_message_text.assert_awaited()
    enabled_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert enabled_markup is not None
    assert markup_has_escape_hatch(enabled_markup)


async def _scenario_premium_marfapr_wizard(db) -> None:
    """§8 Premium — Twitch-sub wizard: auth / check / restore escape hatches."""
    from premium_handlers import on_premium_callback

    uid = _FREE_UID + 41
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")

    application, bot = _app(db)
    bot_twitch = application.bot_data["twitch"]
    bot_twitch.build_authorize_url = MagicMock(return_value="https://id.twitch.tv/oauth")
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:marfapr", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers.twitch_oauth_redirect_uri", return_value="https://bot.example/oauth"
    ), patch(
        "premium_handlers.create_pending_login_state", return_value="state"
    ):
        await on_premium_callback(update, ctx)
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    assert any(
        urlparse(cell.url or "").hostname == "id.twitch.tv"
        for row in markup.inline_keyboard
        for cell in row
    ), "unlinked marfapr step must offer Twitch authorize URL"
    assert markup_has_escape_hatch(markup)
    text = query.edit_message_text.await_args.args[0]
    assert "Авторизуйтесь" in text or "авторизуйтесь" in text.lower()
    cap.assert_turn("premium_marfapr_auth")

    db.set_premium_twitch(
        uid, active=False, twitch_user_id="tw_flow", refresh_token="rt_flow"
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:marfapr", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:marfapr_check" in cbs
    assert markup_has_escape_hatch(markup)
    cap.assert_turn("premium_marfapr_check")

    from i18n import dm_main_menu_keyboard
    from premium_handlers import _twitch_grace_warning_markup

    grace_kb = _twitch_grace_warning_markup("ru")
    assert markup_has_escape_hatch(grace_kb) or any(
        (b.callback_data or "") == "dm_menu"
        for row in grace_kb.inline_keyboard
        for b in row
    )
    grace_cbs = {
        cell.callback_data
        for row in grace_kb.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:marfapr" in grace_cbs
    assert "dm_menu" in grace_cbs
    assert markup_has_escape_hatch(dm_main_menu_keyboard("ru"))


async def _scenario_premium_get_free_label(db) -> None:
    """§8 Premium — Get for free / Add label screens keep Back; refuse toggle."""
    from premium_handlers import on_premium_callback

    uid = _FREE_UID + 43
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:get_free", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    query.edit_message_text.assert_awaited()
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:label" in cbs
    assert "premium:marfapr" in cbs
    assert "premium:feat_back" in cbs
    assert markup_has_escape_hatch(markup), "get_free submenu missing Back"
    cap.assert_turn("premium_get_free")

    update, query = _cb_update(uid, "premium:label", cap)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:label_toggle" in cbs
    assert "premium:feat_back" in cbs
    assert markup_has_escape_hatch(markup), "label screen missing Back"
    text = query.edit_message_text.await_args.args[0]
    assert "500" in text
    cap.assert_turn("premium_label")

    # Toggle on without conditions → alert refuse; checkbox stays off.
    update, query = _cb_update(uid, "premium:label_toggle", cap)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium.premium_label_conditions_ok", new=AsyncMock(return_value=False)
    ):
        await on_premium_callback(update, ctx)
    query.answer.assert_awaited()
    ans_kwargs = query.answer.await_args.kwargs
    assert ans_kwargs.get("show_alert") is True
    assert not db.is_premium_label_enabled(uid)
    query.edit_message_text.assert_not_awaited()


async def _scenario_premium_channel_ad(db) -> None:
    """§8 Premium — channel advertising intro Back; owned cancel escape."""
    import time

    from i18n import premium_owned_keyboard
    from premium_handlers import on_premium_callback

    uid = _FREE_UID + 31
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:channel", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    query.edit_message_text.assert_awaited()
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    assert markup_has_escape_hatch(markup), "channel ad intro missing Back"
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:channel_confirm" in cbs
    assert "premium:feat_back" in cbs
    cap.assert_turn("premium_channel_ad_intro")

    db.upsert_premium_channel(
        twitch_user_id="flow_ch_ad",
        twitch_login="flowadstreamer",
        display_name="Flow Ad",
        owner_telegram_id=uid,
        charge_id="chg_flow_ch_ad",
        until_unix=int(time.time()) + 86400,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:owned", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    assert markup_has_escape_hatch(markup), "owned channel ad missing Back"
    owned_cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:cancel_channel:flow_ch_ad" in owned_cbs
    assert "premium:feat_back" in owned_cbs
    assert markup_has_escape_hatch(
        premium_owned_keyboard(
            "ru",
            stars_cancelable=False,
            feature_ids=[],
            channel_cancelable=[("flow_ch_ad", "Flow Ad")],
        )
    )
    cap.assert_turn("premium_channel_ad_owned")

    update, query = _cb_update(uid, "premium:cancel_channel:flow_ch_ad", cap)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    reason_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert reason_markup is not None
    assert markup_has_escape_hatch(reason_markup), "cancel reason missing Back"
    reason_cbs = {
        cell.callback_data
        for row in reason_markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:cancel_reason:channel:flow_ch_ad:price" in reason_cbs
    assert "premium:owned" in reason_cbs
    ch = db.get_premium_channel("flow_ch_ad")
    assert ch is not None and ch.canceled is False

    update, query = _cb_update(
        uid, "premium:cancel_reason:channel:flow_ch_ad:price", cap
    )
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers._cancel_telegram_star_subscription",
        new=AsyncMock(return_value=True),
    ):
        await on_premium_callback(update, ctx)
    ch = db.get_premium_channel("flow_ch_ad")
    assert ch is not None and ch.canceled is True
    query.edit_message_text.assert_awaited()
    cap.assert_turn("premium_channel_ad_cancel_reason")


async def _scenario_premium_gate_buy_feat(db) -> None:
    """§8 Premium gate — buy_feat invoice; get opens intent screen."""
    from telegram.ext import ConversationHandler

    from handlers.wizard import on_premium_gate
    import premium as prem

    uid = _FREE_UID + 34
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")

    markup = premium_gate_keyboard(
        "ru",
        first_step=True,
        buy_feature_id="alert_types",
        buy_stars=prem.stars_feature_price(uid),
    )
    assert markup_has_escape_hatch(markup)
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium_gate:buy_feat" in cbs
    assert "premium_gate:get" in cbs
    assert "premium_gate:cancel" in cbs

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium_gate:buy_feat", cap)
    ctx = _ctx(
        application,
        user_data={
            "premium_gate_feature": "alert_type",
            "premium_gate_first": True,
        },
    )
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers.start_feature_invoice", new=AsyncMock()
    ) as inv:
        state = await on_premium_gate(update, ctx)
    inv.assert_awaited()
    assert inv.await_args.kwargs.get("feature_ids") == ["alert_types"]
    assert state == ConversationHandler.END
    cap.assert_turn("premium_gate_buy_feat")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium_gate:get", cap)
    ctx = _ctx(
        application,
        user_data={
            "premium_gate_feature": "alert_type",
            "premium_gate_first": True,
        },
    )
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers.open_premium_intent_screen", new=AsyncMock()
    ) as intent:
        state = await on_premium_gate(update, ctx)
    intent.assert_awaited()
    assert intent.await_args.kwargs.get("source") == "premium_gate"
    assert intent.await_args.kwargs.get("feature") == "alert_type"
    assert state == ConversationHandler.END
    cap.assert_turn("premium_gate_get_intent")


async def _scenario_premium_cancel_reason(db) -> None:
    """§8 Premium — Stars cancel asks reason, then cancels on pick."""
    import time

    import premium as prem
    from premium_handlers import on_premium_callback

    uid = _FREE_UID + 35
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    db.set_premium_stars(
        uid,
        charge_id="chg_flow_stars_cancel",
        until_unix=int(time.time()) + 86400,
        canceled=False,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:cancel", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    assert markup_has_escape_hatch(markup), "stars cancel reason missing Back"
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:cancel_reason:stars::price" in cbs
    assert "premium:cancel_reason:stars::skip" in cbs
    assert "premium:cancel_reason:stars::other" in cbs
    assert "premium:owned" in cbs
    assert markup_has_escape_hatch(
        premium_cancel_reason_keyboard("ru", kind="stars", target="")
    )
    assert prem.get_status(db, uid).stars_canceled is False
    ask_text = query.edit_message_text.await_args.args[0]
    assert ask_text == t("premium_cancel_reason_ask", "ru")
    cap.assert_turn("premium_cancel_reason_ask")

    # «Другое» → free-text prompt (no cancel yet).
    update, query = _cb_update(uid, "premium:cancel_reason:stars::other", cap)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    assert prem.get_status(db, uid).stars_canceled is False
    other_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert other_markup is not None
    assert markup_has_escape_hatch(other_markup)
    assert query.edit_message_text.await_args.args[0] == t(
        "premium_cancel_reason_other_ask", "ru"
    )
    assert ctx.user_data.get("premium_awaiting_cancel_reason")
    cap.assert_turn("premium_cancel_reason_other_ask")

    # Free text → cancel + reason_text.
    from premium_handlers import cancel_reason_wiz_text

    msg_update = _msg_update(uid, "Не пользуюсь алертами каждый день", cap)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers._cancel_telegram_star_subscription",
        new=AsyncMock(return_value=True),
    ), patch("premium_handlers.analytics.capture") as capture:
        consumed = await cancel_reason_wiz_text(msg_update, ctx)
    assert consumed is True
    assert prem.get_status(db, uid).stars_canceled is True
    capture.assert_any_call(
        uid,
        "premium_cancel_reason",
        {
            "reason": "other",
            "kind": "stars",
            "target": "",
            "lucky": False,
            "reason_text": "Не пользуюсь алертами каждый день",
        },
    )

    # Skip path on a fresh Stars sub.
    uid2 = _FREE_UID + 36
    db.upsert_user(uid2)
    db.set_user_locale(uid2, "ru")
    db.set_premium_stars(
        uid2,
        charge_id="chg_flow_stars_skip",
        until_unix=int(time.time()) + 86400,
        canceled=False,
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid2, "premium:cancel_reason:stars::skip", cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers._cancel_telegram_star_subscription",
        new=AsyncMock(return_value=True),
    ), patch("premium_handlers.analytics.capture") as capture_skip:
        await on_premium_callback(update, ctx)
    assert prem.get_status(db, uid2).stars_canceled is True
    capture_skip.assert_any_call(
        uid2,
        "premium_cancel_reason",
        {
            "reason": "skip",
            "kind": "stars",
            "target": "",
            "lucky": False,
        },
    )
    done_text = query.edit_message_text.await_args.args[0]
    assert "Автопродление" in done_text


async def _scenario_premium_user_refund(db) -> None:
    """§8 Premium — Request refund → list → confirm Yes/No; no surcharge."""
    import premium as prem
    from premium_handlers import on_premium_callback

    uid = _FREE_UID + 37
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    now = int(time.time())
    charge_id = "chg_flow_user_refund"
    until = now + 30 * 86400
    prem.apply_features_payment(
        db,
        uid,
        feature_ids=["alert_types"],
        charge_id=charge_id,
        until_unix=until,
        stars_paid=20,
    )
    db.record_premium_purchase(
        user_id=uid,
        charge_id=charge_id,
        kind="feat",
        stars=20,
        features="alert_types",
        until_unix=until,
    )
    with db._conn() as conn:
        conn.execute(
            "UPDATE premium_purchases SET paid_at = datetime(?, 'unixepoch') "
            "WHERE charge_id = ?",
            (now - 3600, charge_id),
        )
    purchase = db.get_premium_purchase_by_charge(charge_id)
    assert purchase is not None
    assert prem.user_has_refundable_premium(db, uid)

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    ctx = _ctx(application)

    update, query = _cb_update(uid, "premium:refund", cap)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    list_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert list_markup is not None
    assert markup_has_escape_hatch(list_markup)
    assert markup_has_escape_hatch(
        premium_refund_list_keyboard("ru", [(purchase.id, "x")])
    )
    assert query.edit_message_text.await_args.args[0] == t(
        "premium_refund_intro", "ru"
    )
    cbs = {
        cell.callback_data
        for row in list_markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert f"premium:refund_pick:{purchase.id}" in cbs
    assert "premium:feat_back" in cbs
    cap.assert_turn("premium_refund_list")

    update, query = _cb_update(
        uid, f"premium:refund_pick:{purchase.id}", cap
    )
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    confirm_markup = query.edit_message_text.await_args.kwargs.get(
        "reply_markup"
    )
    assert confirm_markup is not None
    assert markup_has_escape_hatch(confirm_markup)
    assert markup_has_escape_hatch(
        premium_refund_confirm_keyboard("ru", purchase.id)
    )
    confirm_text = query.edit_message_text.await_args.args[0]
    assert confirm_text.startswith("Отменить подписку на ")
    confirm_cbs = {
        cell.callback_data
        for row in confirm_markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert f"premium:refund_yes:{purchase.id}" in confirm_cbs
    assert f"premium:refund_no:{purchase.id}" in confirm_cbs
    cap.assert_turn("premium_refund_confirm")

    # No → abort, entitlement stays (text-only; no keyboard).
    update, query = _cb_update(
        uid, f"premium:refund_no:{purchase.id}", cap
    )
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    assert query.edit_message_text.await_args.args[0] == t(
        "premium_refund_aborted", "ru"
    )
    assert prem.get_status(db, uid).feature_active("alert_types")

    # Yes → refund API + revoke; no leftover-days surcharge.
    update, query = _cb_update(
        uid, f"premium:refund_yes:{purchase.id}", cap
    )
    bot.refund_star_payment = AsyncMock(return_value=True)
    bot.edit_user_star_subscription = AsyncMock(return_value=True)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers.analytics.capture"
    ) as capture:
        await on_premium_callback(update, ctx)
    bot.refund_star_payment.assert_awaited_once()
    assert query.edit_message_text.await_args.args[0] == t(
        "premium_refund_done", "ru"
    )
    assert not prem.get_status(db, uid).feature_active("alert_types")
    row = db.get_premium_purchase_by_charge(charge_id)
    assert row is not None and row.user_refund is True
    assert (
        prem.record_refund_surcharge_for_charge(
            db, uid, charge_id, refund_unix=now
        )
        == 0
    )
    capture.assert_any_call(
        uid,
        "premium_user_refund",
        {
            "charge_id": charge_id,
            "purchase_id": purchase.id,
            "kind": "feat",
            "stars": 20,
            "revoked": ["alert_types"],
        },
    )


async def _scenario_premium_promo_step(db) -> None:
    """§8 Premium — promo prompt has Skip/Back; skipped when no applicable codes."""
    from premium_handlers import on_premium_callback
    from i18n import premium_promo_keyboard as promo_kb

    uid = _FREE_UID + 31
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    db.add_alert_history(
        uid,
        subscription_id=None,
        twitch_username="promo",
        alert_type="live",
        message_text="promo alert",
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update, query = _cb_update(uid, "premium:month_sub", cap)
    query.get_bot = MagicMock(return_value=bot)
    ctx = _ctx(application)
    # Keep pending pay so promo_cancel has something to clear.
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium.has_applicable_promo_for_user", return_value=True
    ):
        await on_premium_callback(update, ctx)
    query.edit_message_text.assert_awaited()
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    assert markup_has_escape_hatch(markup), "premium promo step missing Skip/Back"
    cbs = {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }
    assert "premium:promo_skip" in cbs
    assert "premium:promo_cancel" in cbs
    assert "premium:promo_enter" in cbs
    assert markup_has_escape_hatch(promo_kb("ru"))
    assert ctx.user_data.get("premium_pending_pay")
    cap.assert_turn("premium_promo_prompt")

    update, query = _cb_update(uid, "premium:promo_cancel", cap)
    query.get_bot = MagicMock(return_value=bot)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers.send_premium_screen", new=AsyncMock()
    ) as send_prem:
        await on_premium_callback(update, ctx)
    send_prem.assert_awaited()
    assert "premium_pending_pay" not in ctx.user_data

    # Lifetime: Halloween excludes life → invoice without promo prompt.
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    bot.create_invoice_link = AsyncMock(return_value="https://t.me/$life")
    update, query = _cb_update(uid, "premium:life", cap)
    query.get_bot = MagicMock(return_value=bot)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    bot.create_invoice_link.assert_awaited()
    last_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    last_cbs = {
        cell.callback_data
        for row in (getattr(last_markup, "inline_keyboard", None) or [])
        for cell in row
        if cell.callback_data
    }
    assert "premium:promo_enter" not in last_cbs
    assert not ctx.user_data.get("premium_pending_pay")


async def _scenario_premium_plan_blocked_by_features(db) -> None:
    """§8 Premium — month tap with à la carte: reason + date, no invoice."""
    from premium import apply_features_payment
    from premium_handlers import on_premium_callback

    uid = _FREE_UID + 41
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    db.add_alert_history(
        uid,
        subscription_id=None,
        twitch_username="ac41",
        alert_type="live",
        message_text="à la carte alert",
    )
    until_feat = int(time.time()) + 10 * 86400
    apply_features_payment(
        db,
        uid,
        feature_ids=["advanced_mode"],
        charge_id="stx_ac41",
        until_unix=until_feat,
        stars_paid=20,
    )

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    bot.create_invoice_link = AsyncMock(return_value="https://t.me/$blocked")
    update, query = _cb_update(uid, "premium:month", cap)
    query.get_bot = MagicMock(return_value=bot)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_callback(update, ctx)
    # Plan tap must not create a Stars invoice while à la carte is active.
    bot.create_invoice_link.assert_not_awaited()
    blocked_text = query.edit_message_text.await_args.args[0]
    assert "Полный план сейчас недоступен" in blocked_text
    assert "Оплата полного плана будет доступна с" in blocked_text
    assert "Продвинутые опции оповещений" in blocked_text
    assert "Пока включено автопродление" in blocked_text
    assert "Инвайт-ссылки" not in blocked_text
    blocked_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert blocked_markup is not None
    assert any(
        cell.callback_data == "premium:feat_back"
        for row in blocked_markup.inline_keyboard
        for cell in row
        if cell.callback_data
    )


async def _scenario_premium_stars_invoice(db) -> None:
    """§8 Premium — Stars invoice for ru includes «Купить Stars картой РФ»."""
    from i18n import PREMIUM_STARS_CARD_URL, premium_invoice_link_keyboard
    from premium_handlers import on_premium_callback

    static_ru = premium_invoice_link_keyboard(
        "ru", pay_label=btn("premium_pay", "ru"), pay_url="https://t.me/$x"
    )
    assert static_ru.inline_keyboard[0][0].url == PREMIUM_STARS_CARD_URL
    assert static_ru.inline_keyboard[0][0].text == btn("premium_buy_stars_card", "ru")
    assert static_ru.inline_keyboard[1][0].url == "https://t.me/$x"
    static_en = premium_invoice_link_keyboard(
        "en", pay_label=btn("premium_pay", "en"), pay_url="https://t.me/$x"
    )
    assert len(static_en.inline_keyboard) == 1
    assert all(
        (cell.url or "") != PREMIUM_STARS_CARD_URL
        for row in static_en.inline_keyboard
        for cell in row
    )

    uid = _FREE_UID + 32
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    db.add_alert_history(
        uid,
        subscription_id=None,
        twitch_username="stars",
        alert_type="live",
        message_text="stars alert",
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    bot.create_invoice_link = AsyncMock(return_value="https://t.me/$month")
    update, query = _cb_update(uid, "premium:month", cap)
    query.get_bot = MagicMock(return_value=bot)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium.has_applicable_promo_for_user", return_value=False
    ):
        await on_premium_callback(update, ctx)
    # Month tap now asks once-vs-subscription before any invoice.
    bot.create_invoice_link.assert_not_awaited()
    renew_markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    renew_cbs = {
        cell.callback_data
        for row in (getattr(renew_markup, "inline_keyboard", None) or [])
        for cell in row
        if cell.callback_data
    }
    assert "premium:month_once" in renew_cbs
    assert "premium:month_sub" in renew_cbs
    assert "premium:feat_back" in renew_cbs

    update, query = _cb_update(uid, "premium:month_sub", cap)
    query.get_bot = MagicMock(return_value=bot)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium.has_applicable_promo_for_user", return_value=False
    ):
        await on_premium_callback(update, ctx)
    bot.create_invoice_link.assert_awaited()
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    assert markup is not None
    urls = {
        cell.url
        for row in markup.inline_keyboard
        for cell in row
        if cell.url
    }
    texts = {cell.text for row in markup.inline_keyboard for cell in row if cell.text}
    assert PREMIUM_STARS_CARD_URL in urls
    assert "https://t.me/$month" in urls
    assert btn("premium_buy_stars_card", "ru") in texts
    assert "premium:promo_enter" not in {
        cell.callback_data
        for row in markup.inline_keyboard
        for cell in row
        if cell.callback_data
    }

    uid_en = _FREE_UID + 33
    db.upsert_user(uid_en)
    db.set_user_locale(uid_en, "en")
    db.add_alert_history(
        uid_en,
        subscription_id=None,
        twitch_username="stars_en",
        alert_type="live",
        message_text="stars alert",
    )
    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    bot.create_invoice_link = AsyncMock(return_value="https://t.me/$month_en")
    update, query = _cb_update(uid_en, "premium:month_sub", cap)
    query.get_bot = MagicMock(return_value=bot)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium.has_applicable_promo_for_user", return_value=False
    ):
        await on_premium_callback(update, ctx)
    markup = query.edit_message_text.await_args.kwargs.get("reply_markup")
    urls = {
        cell.url
        for row in (getattr(markup, "inline_keyboard", None) or [])
        for cell in row
        if cell.url
    }
    assert PREMIUM_STARS_CARD_URL not in urls
    assert "https://t.me/$month_en" in urls


async def _scenario_premium_early_soft(db) -> None:
    """§8 Premium — soft intro before paywall for first-day users without alerts."""
    from premium_handlers import on_premium_early, open_premium_menu

    uid = _FREE_UID + 22
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(uid, btn("premium", "ru"), cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await open_premium_menu(update, ctx)
    soft_cbs = {
        cell.callback_data
        for markup in cap.markups
        for row in (getattr(markup, "inline_keyboard", None) or [])
        for cell in row
        if cell.callback_data
    }
    assert "premium_early:continue" in soft_cbs
    assert "premium_early:back" in soft_cbs
    assert markup_has_escape_hatch(premium_early_keyboard("ru"))
    cap.assert_turn("premium_early_soft_shown")

    update, query = _cb_update(uid, "premium_early:back", cap)
    with patch("config.show_premium_ui", return_value=True):
        await on_premium_early(update, ctx)
    cap.assert_turn("premium_early_soft_back")

    application, bot = _app(db)
    cap = _BotCapture()
    cap.wrap(bot)
    update = _msg_update(uid, btn("premium", "ru"), cap)
    ctx = _ctx(application)
    with patch("config.show_premium_ui", return_value=True):
        await open_premium_menu(update, ctx)
    cap.markups.clear()
    update, query = _cb_update(uid, "premium_early:continue", cap)
    with patch("config.show_premium_ui", return_value=True), patch(
        "premium_handlers.send_premium_screen", new=AsyncMock()
    ) as send_prem:
        await on_premium_early(update, ctx)
    send_prem.assert_awaited()
    assert send_prem.await_args.kwargs.get("source") == "menu_early"


async def _run_flow_nav_checks() -> None:
    # Skip pulse settle delay (0.35s) so flow_nav stays fast under CI.
    with patch("bot_helpers.asyncio.sleep", new=AsyncMock()), tempfile.TemporaryDirectory() as td:
        db = open_database(Path(td) / "flow_nav.db")
        db.upsert_user(_FREE_UID)
        db.set_user_locale(_FREE_UID, "ru")
        await _scenario_menus_and_wizards(db)
        await _scenario_welcome_demo(db)
        await _scenario_welcome_start_ctas(db)
        await _scenario_welcome_demo_offer(db)
        await _scenario_premium_early_soft(db)
        await _scenario_premium_promo_step(db)
        await _scenario_premium_plan_blocked_by_features(db)
        await _scenario_premium_stars_invoice(db)
        await _scenario_premium_marfapr_wizard(db)
        await _scenario_premium_get_free_label(db)
        await _scenario_premium_channel_ad(db)
        await _scenario_premium_gate_buy_feat(db)
        await _scenario_premium_cancel_reason(db)
        await _scenario_premium_user_refund(db)
        await _scenario_wizard_channel_step(db)
        await _scenario_wizard_external_channel(db)
        await _scenario_wizard_external_extras_and_cover(db)
        await _scenario_wizard_image_position(db)
        await _scenario_wizard_team_channel(db)
        await _scenario_wizard_channel_dup_by_type(db)
        await _scenario_subscriptions(db)
        await _scenario_settings_and_partner(db)
        await _scenario_ignore_igdb(db)
        await _scenario_admin_command(db)
        await _scenario_admin_broadcast(db)
        await _scenario_admin_subscription_lookup(db)
        await _scenario_knockads_review(db)
        await _scenario_dm_main_menu(db)
        await _scenario_feedback(db)
        await _scenario_wizard_deep(db)
        await _scenario_wizard_manual_template_confirm(db)
        await _scenario_wizard_end_stream_stats(db)
        await _scenario_wizard_template_typo(db)
        await _scenario_wizard_dest_test_skip_early(db)
        await _scenario_wizard_dest_early_only(db)
        await _scenario_wizard_dest_early_skip(db)
        await _scenario_wizard_dest_waiting_bot(db)
        await _scenario_wizard_dest_selection_abandoned(db)
        await _scenario_wizard_dest_bind_already_member(db)
        await _scenario_wizard_dest_pick_existing(db)
        await _scenario_wizard_dest_private_start_bind_resume(db)
        await _scenario_wizard_dest_retry_sets_delete_old_state(db)
        await _scenario_wizard_dest_continue(db)
        await _scenario_wizard_draft_resume(db)
        await _scenario_wizard_draft_remind_dm(db)
        await _scenario_wizard_menu_keeps_session(db)
        await _scenario_wizard_finish(db)
        await _scenario_wizard_editor_screen(db)
        await _scenario_wizard_edit_deletes_previous_card(db)
        await _scenario_wizard_finish_only_setup_done(db)
        await _scenario_wizard_dest_matrix_finish(db)
        await _scenario_wizard_finish_after_autosave(db)
        await _scenario_wizard_final_dest_manual_template(db)
        await _scenario_setup_test_alert(db)
        await _scenario_wizard_dest_streamer_topic(db)
        await _scenario_wizard_dest_streamer_topic_skipped(db)
        await _scenario_wizard_dest_discord(db)
        await _scenario_wizard_dest_webhook(db)
        await _scenario_wizard_custom_buttons(db)
        await _scenario_subscriptions_edit_custom_buttons(db)
        await _scenario_wizard_drops_game(db)
        await _scenario_wizard_game_alert(db)
        await _scenario_wizard_game_alert_delivery(db)
        await _scenario_wizard_release_alert(db)
        await _scenario_wizard_release_pick_pages(db)
        await _scenario_release_notify_delete(db)
        await _scenario_subscriptions_edit_release(db)
        await _scenario_wizard_giveaways_hub(db)
        await _scenario_wizard_giveaways_discount(db)
        await _scenario_steam_library_import(db)
        await _scenario_subscriptions_list_steam_sync(db)
        await _scenario_wizard_alert_type_other(db)
        await _scenario_wizard_alert_type_picker(db)
        await _scenario_wizard_ai_subscription(db)
        await _scenario_menu_fullwidth_button_rows(db)

        await _scenario_stream_chat_webapp_and_menu_commands(db)
        await _scenario_other_game_info(db)
        await _scenario_other_channel_stats(db)
        await _scenario_other_audio_watch(db)
        await _scenario_wizard_extras_checkboxes(db)
        await _scenario_wizard_no_save_draft(db)
        await _scenario_wizard_unset_dest_enable_blocked(db)
        await _scenario_wizard_repeats_overlap(db)
        await _scenario_wizard_type_and_extras_copy(db)
        await _scenario_end_alert_update_option(db)
        await _scenario_wizard_collab_notify_mode(db)
        await _scenario_wizard_top_donations(db)
        await _scenario_wizard_image_ask(db)
        await _scenario_import(db)
        await _scenario_alert_history(db)
        await _scenario_group_schedule_picker(db)
        await _scenario_subscriptions_edit_pick(db)
        await _scenario_subscriptions_edit_ignore_keywords(db)
        await _scenario_subscriptions_edit_game_alert(db)
        await _scenario_subscriptions_edit_type_copy(db)
        await _scenario_subscriptions_edit_test_alert(db)
        await _scenario_subscriptions_edit_sections(db)
        await _scenario_subscriptions_edit_template_back_finish(db)
        await _scenario_upcoming_schedule_block_repeats(db)
        await _scenario_extras_edit_option_labels(db)
        await _scenario_subscriptions_edit_checkboxes(db)
        await _scenario_alert_settings_no_chat_button(db)
        await _scenario_subscriptions_delete(db)
        await _scenario_share_alert_offer(db)
        await _scenario_premium_gift(db)
        await _scenario_twitch_link_wizard_offer(db)
        await _scenario_subscriptions_list_pages(db)
        await _scenario_schedule_deep(db)
        await _scenario_schedule_vacation(db)
        await _scenario_schedule_skip_today(db)
        await _scenario_schedule_publish_chain(db)
        await _scenario_schedule_deferred_week(db)
        await _scenario_inline_nav_panels(db)
        await _scenario_bot_settings_topics(db)
        await _scenario_bot_settings_team_work(db)
        await _scenario_topics_menu_from_live_topic(db)
        await _scenario_settings_extended(db)
        await _scenario_settings_stream_defaults(db)
        await _scenario_settings_stream_defaults_template(db)
        await _scenario_follow_monitor(db)
        await _scenario_follow_monitor_live(db)
        await _scenario_ai_clips(db)
        await _scenario_vod_proxy(db)


def check_flow_nav() -> None:
    _check_submenu_reply_keyboards()
    _check_inline_wizard_keyboards()
    _check_menu_button_label_fit()
    _check_menu_button_sticky_aliases()
    asyncio.run(_run_flow_nav_checks())
