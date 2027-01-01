"""Handler entrypoint smoke: post-split NameError / Forbidden soft-fail paths.

Exercises free-user and gated branches with mocked Telegram/Twitch — not a live
E2E against Telegram or Twitch APIs.
"""
from __future__ import annotations

import asyncio
import inspect
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import Forbidden
from telegram.constants import ChatType, ParseMode
from telegram.ext import ApplicationHandlerStop, ConversationHandler

from db import open_database
from links import TelegramTopicLink
import premium as prem

_FREE_UID = 900001
_ADMIN_UID = 1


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
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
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


def _cb_update(user_id: int, data: str):
    query = AsyncMock()
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    query.from_user = SimpleNamespace(id=user_id)
    query.message = SimpleNamespace(chat_id=user_id, message_id=1)
    update = MagicMock()
    update.callback_query = query
    update.effective_user = SimpleNamespace(id=user_id, is_bot=False)
    update.effective_message = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    update.effective_message.text = ""
    update.effective_chat = SimpleNamespace(id=user_id)
    return update, query


def _msg_update(user_id: int, text: str = "hi"):
    from telegram import Update

    update = MagicMock(spec=Update)
    update.callback_query = None
    update.effective_user = SimpleNamespace(id=user_id, is_bot=False)
    update.effective_chat = SimpleNamespace(id=user_id, type=ChatType.PRIVATE)
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    msg.text = text
    msg.chat_id = user_id
    update.effective_message = msg
    return update


async def _smoke_schedule(db) -> None:
    import handlers.stream_schedule as schedule_mod
    from handlers.stream_schedule import (
        _complete_schedule_publish,
        _prompt_stream_schedule_fix_game,
        _sched_states,
        format_utc_offset,
        parse_stream_schedule_slots,
        parse_utc_offset_text,
        start_stream_schedule,
        stream_schedule_duration_callback,
        stream_schedule_fix_edit_callback,
        stream_schedule_fix_delete_callback,
        stream_schedule_fix_game,
        stream_schedule_mode_callback,
        stream_schedule_publish_callback,
        stream_schedule_tz,
        stream_schedule_tz_callback,
    )

    # Regression: NameError prem / _wizard (PostHog 01a03a79 / 01a03a80)
    assert schedule_mod.prem is not None
    assert callable(schedule_mod._wizard)

    st = _sched_states()
    db.upsert_user(_FREE_UID)
    db.set_schedule_utc_offset_minutes(_FREE_UID, 180)
    assert db.get_schedule_utc_offset_minutes(_FREE_UID) == 180
    assert parse_utc_offset_text("UTC+3") == 180
    assert parse_utc_offset_text("UTC-5") == -300
    assert format_utc_offset(180) == "UTC+3"

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch("handlers.stream_schedule.beta_features.is_enabled", return_value=False):
        state = await start_stream_schedule(update, ctx)
    assert state == st["STREAM_SCHEDULE_CONFIRM"]

    class _FakeProgress:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    def _fake_progress(*_a, **_k):
        return _FakeProgress()

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with (
        patch("handlers.stream_schedule.beta_features.is_enabled", return_value=True),
        patch("request_progress.request_progress", side_effect=_fake_progress),
    ):
        state = await start_stream_schedule(update, ctx)
    assert state == st["STREAM_SCHEDULE_MODE"]

    # Linked Twitch + existing slots → mode intro includes week preview.
    application, bot = _app(db)
    db.set_schedule_twitch_user_id(_FREE_UID, "tw123")
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with (
        patch("handlers.stream_schedule.beta_features.is_enabled", return_value=True),
        patch(
            "handlers.stream_schedule._slots_until_week_end",
            return_value=[
                {"date": date(2026, 10, 7), "time": "15:30", "game": "Deponia"},
            ],
        ),
        patch(
            "handlers.stream_schedule._owner_vacation_active",
            new=AsyncMock(return_value=False),
        ),
        patch("request_progress.request_progress", side_effect=_fake_progress),
    ):
        state = await start_stream_schedule(update, ctx)
    assert state == st["STREAM_SCHEDULE_MODE"]
    sent = update.effective_message.reply_text.await_args.args[0]
    assert "Актуальные слоты до конца недели" in sent or "Current slots" in sent
    assert "(режим отпуска)" not in sent and "(vacation mode)" not in sent
    assert "15:30" in sent and "Deponia" in sent

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with (
        patch("handlers.stream_schedule.beta_features.is_enabled", return_value=True),
        patch(
            "handlers.stream_schedule._slots_until_week_end",
            return_value=[
                {"date": date(2026, 10, 7), "time": "15:30", "game": "Deponia"},
            ],
        ),
        patch(
            "handlers.stream_schedule._owner_vacation_active",
            new=AsyncMock(return_value=True),
        ),
        patch("request_progress.request_progress", side_effect=_fake_progress),
    ):
        state = await start_stream_schedule(update, ctx)
    assert state == st["STREAM_SCHEDULE_MODE"]
    sent_vac = update.effective_message.reply_text.await_args.args[0]
    assert "(режим отпуска)" in sent_vac or "(vacation mode)" in sent_vac
    db.set_schedule_twitch_user_id(_FREE_UID, "")

    application, bot = _app(db)
    update, query = _cb_update(_FREE_UID, "stream_sched:tz:mode")
    ctx = _ctx(application)
    state = await stream_schedule_tz_callback(update, ctx)
    assert state == st["STREAM_SCHEDULE_TZ"]
    query.edit_message_text.assert_awaited()
    assert "UTC+3" in query.edit_message_text.await_args.args[0]

    application, bot = _app(db)
    update = _msg_update(_FREE_UID, text="UTC-5")
    ctx = _ctx(application, {"stream_schedule_tz_resume": "mode"})
    with patch("request_progress.request_progress", side_effect=_fake_progress):
        state = await stream_schedule_tz(update, ctx)
    assert state == st["STREAM_SCHEDULE_MODE"]
    assert db.get_schedule_utc_offset_minutes(_FREE_UID) == -300
    db.set_schedule_utc_offset_minutes(_FREE_UID, 180)

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "stream_sched:mode:week")
    ctx = _ctx(application)
    state = await stream_schedule_mode_callback(update, ctx)
    assert state == st["STREAM_SCHEDULE_GAME"]

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "ss:pub:1")
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [{"title": "t"}],
            "stream_schedule_updates": [],
        },
    )
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=False),
    ), patch("premium_handlers.send_premium_screen", new=AsyncMock()):
        state = await stream_schedule_publish_callback(update, ctx)
    assert state == ConversationHandler.END

    application, bot = _app(db)
    # Unknown TZ → ask before duration
    db_no_tz = db
    other = _FREE_UID + 1
    db_no_tz.upsert_user(other)
    update, _query = _cb_update(other, "ss:pub:1")
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [{"title": "t"}],
            "stream_schedule_updates": [],
            "stream_schedule_clear_mode": "overlap",
        },
    )
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        state = await stream_schedule_publish_callback(update, ctx)
    assert state == st["STREAM_SCHEDULE_TZ"]

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "ss:pub:1")
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [{"title": "t"}],
            "stream_schedule_updates": [],
            "stream_schedule_clear_mode": "overlap",
        },
    )
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ):
        state = await stream_schedule_publish_callback(update, ctx)
    assert state == st["STREAM_SCHEDULE_DURATION"]

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "ss:pub:1")
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [],
            "stream_schedule_updates": [],
            "stream_schedule_deletes": ["seg1"],
            "stream_schedule_clear_mode": "overlap",
        },
    )
    with patch(
        "handlers.stream_schedule.prem.has_feature",
        new=AsyncMock(return_value=True),
    ), patch(
        "handlers.stream_schedule._start_schedule_publish_auth",
        new=AsyncMock(return_value=ConversationHandler.END),
    ) as publish_auth:
        state = await stream_schedule_publish_callback(update, ctx)
    assert state == ConversationHandler.END
    publish_auth.assert_awaited()

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "ss:fixedit:0")
    ctx = _ctx(
        application,
        {
            "stream_schedule_fix_date": date.today(),
            "stream_schedule_existing": [{"id": "seg1", "time": "12:00"}],
            "stream_schedule_entries": [],
            "stream_schedule_updates": [],
        },
    )
    with patch(
        "handlers.stream_schedule._prompt_stream_schedule_fix_game",
        new=AsyncMock(return_value=st["STREAM_SCHEDULE_FIX_GAME"]),
    ) as prompt:
        await stream_schedule_fix_edit_callback(update, ctx)
    assert ctx.user_data.get("stream_schedule_edit_id") == "seg1"
    prompt.assert_awaited()

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "stream_sched:delete:0")
    ctx = _ctx(
        application,
        {
            "stream_schedule_fix_date": date.today(),
            "stream_schedule_existing": [{"id": "seg1", "time": "12:00", "game": "G"}],
            "stream_schedule_entries": [],
            "stream_schedule_updates": [],
            "stream_schedule_deletes": [],
        },
    )
    with patch(
        "handlers.stream_schedule._show_day_slots",
        new=AsyncMock(return_value=st["STREAM_SCHEDULE_FIX_SLOTS"]),
    ) as show_slots:
        await stream_schedule_fix_delete_callback(update, ctx)
    assert ctx.user_data["stream_schedule_existing"] == []
    assert ctx.user_data["stream_schedule_deletes"] == ["seg1"]
    show_slots.assert_awaited()

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "ss:x")
    ctx = _ctx(application, {"stream_schedule_fix_date": date.today()})
    state = await _prompt_stream_schedule_fix_game(update, ctx, "ru")
    assert state == st["STREAM_SCHEDULE_FIX_GAME"]
    bot.send_message.assert_awaited()

    assert parse_stream_schedule_slots("15:30 Deponia\n18:40 Just Chatting") == [
        ("15:30", "Deponia", ""),
        ("18:40", "Just Chatting", ""),
    ]
    assert parse_stream_schedule_slots(
        "15:30 Deponia | Проходим главу 3\n18:40 Just Chatting | Вечерний чат"
    ) == [
        ("15:30", "Deponia", "Проходим главу 3"),
        ("18:40", "Just Chatting", "Вечерний чат"),
    ]
    assert parse_stream_schedule_slots("bad") is None
    assert parse_stream_schedule_slots("15:30 | only desc") is None
    assert parse_stream_schedule_slots("13:00 L.A.I.R") == [
        ("13:00", "L.A.I.R", ""),
    ]

    from handlers.stream_schedule import clamp_schedule_slot_durations

    # 15:00 + 17:00 with 3h → first ends at 17:00 (120), second keeps 180
    assert clamp_schedule_slot_durations(
        [("2026-09-23", "15:00"), ("2026-09-23", "17:00")], 180
    ) == [120, 180]
    assert clamp_schedule_slot_durations(
        [("2026-09-23", "17:00"), ("2026-09-23", "15:00")], 180
    ) == [180, 120]
    assert clamp_schedule_slot_durations(
        [("2026-09-23", "15:00"), ("2026-09-24", "17:00")], 180
    ) == [180, 180]
    assert clamp_schedule_slot_durations(
        [("2026-09-23", "15:00"), ("2026-09-23", "16:00"), ("2026-09-23", "17:00")],
        180,
    ) == [60, 60, 180]
    # Helix neighbor at 17:00 + new entry 14:30×3h → new slot ends at 17:00
    assert clamp_schedule_slot_durations(
        [("2026-09-23", "17:00"), ("2026-09-23", "14:30")],
        180,
    ) == [180, 150]

    application, bot = _app(db)
    day = date.today()
    update = _msg_update(_FREE_UID, "15:30 Just Chatting\n18:40 Deponia")
    ctx = _ctx(
        application,
        {
            "stream_schedule_fix_date": day,
            "stream_schedule_entries": [],
            "stream_schedule_existing": [],
        },
    )
    with patch(
        "handlers.stream_schedule._show_day_slots",
        new=AsyncMock(return_value=st["STREAM_SCHEDULE_FIX_SLOTS"]),
    ):
        state = await stream_schedule_fix_game(update, ctx)
    assert state == st["STREAM_SCHEDULE_FIX_SLOTS"]
    assert ctx.user_data["stream_schedule_entries"] == [
        {
            "date": day,
            "time": "15:30",
            "game": "Just Chatting",
            "description": "",
        },
        {
            "date": day,
            "time": "18:40",
            "game": "Deponia",
            "description": "",
        },
    ]

    application, bot = _app(db)
    update = _msg_update(_FREE_UID, "19:30 Game")
    ctx = _ctx(
        application,
        {
            "stream_schedule_fix_date": day,
            "stream_schedule_edit_id": "seg1",
            "stream_schedule_updates": [],
            "stream_schedule_entries": [],
            "stream_schedule_existing": [{"id": "seg1", "time": "12:00"}],
        },
    )
    with patch(
        "handlers.stream_schedule._show_day_slots",
        new=AsyncMock(return_value=st["STREAM_SCHEDULE_FIX_SLOTS"]),
    ):
        state = await stream_schedule_fix_game(update, ctx)
    assert state == st["STREAM_SCHEDULE_FIX_SLOTS"]
    assert ctx.user_data["stream_schedule_updates"] == [
        {
            "id": "seg1",
            "date": day,
            "time": "19:30",
            "game": "Game",
            "description": "",
            "is_recurring": False,
        }
    ]

    application, bot = _app(db)
    update = _msg_update(_FREE_UID, "19:30 Game\n20:00 Other")
    ctx = _ctx(
        application,
        {
            "stream_schedule_fix_date": day,
            "stream_schedule_edit_id": "seg1",
            "stream_schedule_updates": [],
            "stream_schedule_entries": [],
            "stream_schedule_existing": [{"id": "seg1", "time": "12:00"}],
        },
    )
    state = await stream_schedule_fix_game(update, ctx)
    assert state == st["STREAM_SCHEDULE_FIX_GAME"]
    assert ctx.user_data.get("stream_schedule_edit_id") == "seg1"
    assert ctx.user_data["stream_schedule_updates"] == []

    application, bot = _app(db)
    update, _query = _cb_update(_FREE_UID, "ss:dur:2")
    ctx = _ctx(
        application,
        {
            "stream_schedule_entries": [
                {"date": day, "time": "19:30", "game": "Game"}
            ],
            "stream_schedule_updates": [],
            "stream_schedule_clear_mode": "overlap",
        },
    )
    with patch(
        "handlers.stream_schedule.twitch_oauth_redirect_uri",
        return_value="",
        create=True,
    ), patch(
        "config.twitch_oauth_redirect_uri", return_value=""
    ):
        state = await stream_schedule_duration_callback(update, ctx)
    assert state == ConversationHandler.END

    application, bot = _app(db)
    await _complete_schedule_publish(application, _FREE_UID, "oauth_error", None)
    await _complete_schedule_publish(application, _FREE_UID, None, None)

    # Non-Partner week publish → deferred until Monday (no Helix clear/create).
    from handlers.stream_schedule import _pending_schedule_publishes

    twitch_defer = MagicMock()
    twitch_defer.get_token_user = MagicMock(return_value={"broadcaster_type": ""})
    twitch_defer.clear_channel_schedule = MagicMock()
    application, bot = _app(db, twitch=twitch_defer)
    application.job_queue = None
    db.upsert_user(_FREE_UID)
    db.set_user_locale(_FREE_UID, "ru")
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
                "refresh_token": "refresh-token-value",
                "twitch_user_id": "tw123",
            },
        )
    assert db.has_any_deferred_schedule_publish()
    due = db.get_due_deferred_schedule_publishes("2099-01-06T00:00:00Z")
    assert len(due) == 1 and due[0][0] == _FREE_UID
    defer_msgs = [
        c.args[1] if len(c.args) > 1 else c.kwargs.get("text")
        for c in bot.send_message.await_args_list
    ]
    assert any("понедельник" in str(t) for t in defer_msgs)
    twitch_defer.clear_channel_schedule.assert_not_called()
    db.clear_deferred_schedule_publish(_FREE_UID)

    # Success path: token already fan-out-saved — no «Save authorization» button.
    twitch_ok = MagicMock()
    twitch_ok.get_token_user = MagicMock(
        return_value={"broadcaster_type": "affiliate"}
    )
    twitch_ok.clear_channel_schedule = MagicMock(return_value=0)
    twitch_ok.create_schedule_segment_with_fallback = MagicMock(
        return_value=(None, False)
    )
    twitch_ok.search_categories = MagicMock(return_value=[])
    application, bot = _app(db, twitch=twitch_ok)
    _pending_schedule_publishes(application)[_FREE_UID] = {
        "entries": [{"date": "2099-01-05", "time": "19:00", "game": "Game"}],
        "updates": [],
        "deletes": [],
        "duration": 120,
        "clear_mode": "all",
        "utc_offset_minutes": 180,
        "force_publish": True,
    }
    with patch("oauth_tokens.apply_oauth_success_tokens", return_value=True), patch(
        "oauth_tokens.restore_after_twitch_oauth", new_callable=AsyncMock
    ), patch(
        "schedule_cancel.refresh_schedule_day_snapshot", return_value=None
    ), patch(
        "schedule_cancel.suppress_schedule_cancel", return_value=None
    ), patch(
        "request_progress.request_progress"
    ) as rp:
        rp.return_value.__aenter__ = AsyncMock(return_value=None)
        rp.return_value.__aexit__ = AsyncMock(return_value=False)
        await _complete_schedule_publish(
            application,
            _FREE_UID,
            None,
            {
                "access_token": "access",
                "refresh_token": "refresh-already-saved",
                "twitch_user_id": "tw123",
            },
        )
    assert not application.bot_data.get("pending_schedule_tokens")
    for call in bot.send_message.await_args_list:
        markup = call.kwargs.get("reply_markup")
        if markup is None and len(call.args) > 2:
            markup = call.args[2]
        data = ""
        if markup is not None:
            data = str(getattr(markup, "inline_keyboard", markup))
        assert "sched_save_token" not in data

    from handlers.stream_schedule import process_vacation_auto_exits

    application, bot = _app(db)
    db.set_vacation_auto_exit_at(_FREE_UID, "2000-01-01T00:00:00Z")
    ctx = _ctx(application)
    await process_vacation_auto_exits(ctx)
    bot.send_message.assert_awaited()
    fail_text = bot.send_message.await_args.args[1]
    assert "режима отпуска" in fail_text or "vacation" in fail_text.lower()
    assert db.get_due_vacation_auto_exits("2099-01-01T00:00:00Z") == []

    application, bot = _app(db)
    db.set_vacation_auto_exit_at(_FREE_UID, "2000-01-01T00:00:00Z")
    db.upsert_twitch_sync(
        owner_id=_FREE_UID,
        twitch_user_id="123",
        refresh_token="rt",
        period_days=0,
        next_sync_at="9999-12-31T00:00:00+00:00",
        last_sync_at=None,
    )
    twitch = application.bot_data["twitch"]
    twitch.refresh_user_token = MagicMock(side_effect=RuntimeError("token dead"))
    ctx = _ctx(application)
    await process_vacation_auto_exits(ctx)
    bot.send_message.assert_awaited()
    fail_text2 = bot.send_message.await_args.args[1]
    assert "token dead" not in fail_text2
    assert "API" in fail_text2 or "api" in fail_text2.lower() or "Twitch" in fail_text2
    assert db.has_any_vacation_auto_exit() is False

    db.set_vacation_auto_exit_at(_FREE_UID, "2099-01-01T00:00:00Z")
    assert db.has_any_vacation_auto_exit() is True
    db.set_vacation_auto_exit_at(_FREE_UID, None)
    assert db.has_any_vacation_auto_exit() is False

    # Skip today's stream — Helix is_canceled for remaining today's slots.
    from handlers.stream_schedule import _pending_schedule_skip_today

    application, bot = _app(db)
    db.set_schedule_utc_offset_minutes(_FREE_UID, 0)
    _pending_schedule_skip_today(application)[_FREE_UID] = {"action": "skip_today"}
    twitch_skip = application.bot_data["twitch"]
    twitch_skip.update_schedule_segment = MagicMock()
    with patch(
        "handlers.stream_schedule._today_skippable_segment_ids",
        return_value=["seg-today"],
    ), patch(
        "oauth_tokens.apply_oauth_success_tokens", MagicMock()
    ), patch(
        "oauth_tokens.restore_after_twitch_oauth", new=AsyncMock()
    ):
        await _complete_schedule_publish(
            application,
            _FREE_UID,
            None,
            {
                "access_token": "tok",
                "refresh_token": "ref",
                "twitch_user_id": "b1",
            },
        )
    twitch_skip.update_schedule_segment.assert_called_once_with(
        "tok", "b1", "seg-today", is_canceled=True
    )
    sent_skip = " ".join(
        str(c.args[1]) for c in bot.send_message.await_args_list if c.args
    )
    assert "пропущен" in sent_skip.lower() or "skip" in sent_skip.lower()
    assert _FREE_UID not in _pending_schedule_skip_today(application)

    application, bot = _app(db)
    _pending_schedule_skip_today(application)[_FREE_UID] = {"action": "skip_today"}
    with patch(
        "handlers.stream_schedule._today_skippable_segment_ids",
        return_value=[],
    ), patch(
        "oauth_tokens.apply_oauth_success_tokens", MagicMock()
    ), patch(
        "oauth_tokens.restore_after_twitch_oauth", new=AsyncMock()
    ):
        await _complete_schedule_publish(
            application,
            _FREE_UID,
            None,
            {
                "access_token": "tok",
                "refresh_token": "ref",
                "twitch_user_id": "b1",
            },
        )
    sent_none = " ".join(
        str(c.args[1]) for c in bot.send_message.await_args_list if c.args
    )
    assert "нет эфиров" in sent_none.lower() or "no streams" in sent_none.lower()

    # After bot restart: conversation gone, slots/vacation inline still on screen.
    from bot import orphan_stream_schedule_callback

    application, bot = _app(db)
    application.bot_data["main_conv"] = None
    update, query = _cb_update(_FREE_UID, "stream_sched:cancel")
    ctx = _ctx(application, {"stream_schedule_dates": [date.today()]})
    await orphan_stream_schedule_callback(update, ctx)
    query.answer.assert_awaited()
    bot.send_message.assert_awaited()
    assert ctx.user_data == {}

    application, bot = _app(db)
    key = (_FREE_UID, _FREE_UID)
    conv = MagicMock()
    conv._get_key = MagicMock(return_value=key)
    conv._conversations = {key: st["STREAM_SCHEDULE_GAME"]}
    application.bot_data["main_conv"] = conv
    update, query = _cb_update(_FREE_UID, "stream_sched:skip")
    ctx = _ctx(application, {"stream_schedule_index": 0})
    await orphan_stream_schedule_callback(update, ctx)
    query.answer.assert_not_awaited()
    assert ctx.user_data.get("stream_schedule_index") == 0

    import bot as _bot_mod

    _build_src = inspect.getsource(_bot_mod.build_application)
    assert "orphan_stream_schedule_callback" in _build_src
    assert r"^(stream_sched:|vac:)" in _build_src


async def _smoke_settings_oauth(db) -> None:
    from handlers.settings import (
        complete_chat_oauth,
        complete_whisper_oauth,
        notify_whisper_received,
        on_whisper_eventsub_revoked,
        open_settings_menu,
        open_stream_chat,
        open_sys_notifications_menu,
        open_whisper_alerts_menu,
    )

    application, bot = _app(db)
    alert = SimpleNamespace(owner_id=_FREE_UID, twitch_login="x")
    event = SimpleNamespace(
        to_user_id="tw1",
        from_user_id="tw2",
        to_user_login="a",
        from_user_login="b",
        from_user_name="Bob",
        text="hello",
    )
    with patch.object(
        db, "get_whisper_alerts_by_twitch_user_id", return_value=[alert]
    ), patch.object(db, "is_bot_blocked", return_value=False):
        await notify_whisper_received(application, event)
    bot.send_message.assert_awaited()

    bot_forbidden = AsyncMock()
    bot_forbidden.send_message = AsyncMock(side_effect=Forbidden("blocked"))
    application.bot = bot_forbidden
    with patch.object(
        db, "get_whisper_alerts_by_twitch_user_id", return_value=[alert]
    ), patch.object(db, "is_bot_blocked", return_value=False), patch.object(
        db, "set_bot_blocked"
    ) as set_blocked:
        await notify_whisper_received(application, event)
        set_blocked.assert_called_with(_FREE_UID, True)

    application.bot = bot
    with patch.object(
        db, "disable_whisper_alerts_for_twitch_user", return_value=[_FREE_UID]
    ), patch.object(db, "is_bot_blocked", return_value=False):
        await on_whisper_eventsub_revoked(application, "tw1")

    await complete_whisper_oauth(application, _FREE_UID, "access_denied", None)
    await complete_whisper_oauth(
        application, _FREE_UID, None, {"access_token": "", "twitch_user_id": ""}
    )
    await complete_chat_oauth(application, _FREE_UID, "err", None)
    await complete_chat_oauth(
        application,
        _FREE_UID,
        None,
        {
            "refresh_token": "rt",
            "twitch_user_id": "99",
            "twitch_login": "u",
        },
    )
    assert db.get_chat_auth(_FREE_UID).twitch_login == "u"

    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch("beta.is_enabled", return_value=False):
        await open_stream_chat(update, ctx)
    update.effective_message.reply_text.assert_awaited()

    for opener in (
        open_settings_menu,
        open_whisper_alerts_menu,
        open_sys_notifications_menu,
    ):
        update = _msg_update(_FREE_UID)
        ctx = _ctx(application)
        bot.send_message.reset_mock()
        await opener(update, ctx)
        # Settings uses send_message + inline panel; others may reply_text.
        assert (
            update.effective_message.reply_text.await_count
            + bot.send_message.await_count
            >= 1
        ), opener.__name__


async def _smoke_watch(db) -> None:
    from telegram.ext import ConversationHandler

    from handlers.watch import (
        _go_watch_filters_prompt,
        _ws,
        _start_watch_wizard,
        receive_watch_category_callback,
        receive_watch_mode_callback,
        start_what_to_watch,
    )

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    state = await start_what_to_watch(update, ctx)
    assert state == _ws()["WATCH_PICK"]

    update, _query = _cb_update(_FREE_UID, "watch_cat:lucky")
    ctx = _ctx(application, {"watch_categories": []})
    with patch(
        "handlers.watch._fetch_lucky_watch_suggestions",
        new=AsyncMock(return_value=([], [], [])),
    ):
        state = await receive_watch_category_callback(update, ctx)
    assert state == _ws()["WATCH_CATEGORIES"]

    update, _query = _cb_update(_FREE_UID, "watch_mode:search")
    ctx = _ctx(application)
    with patch(
        "handlers.watch._start_watch_wizard",
        new=AsyncMock(return_value=_ws()["WATCH_CATEGORIES"]),
    ) as start_wiz:
        state = await receive_watch_mode_callback(update, ctx)
    start_wiz.assert_awaited()
    assert state == _ws()["WATCH_CATEGORIES"]
    assert ctx.user_data["watch_create_alert"] is False

    update, _query = _cb_update(_FREE_UID, "watch_mode:alert")
    ctx = _ctx(application)
    with patch(
        "handlers.watch._start_watch_wizard",
        new=AsyncMock(return_value=_ws()["WATCH_CATEGORIES"]),
    ) as start_wiz:
        state = await receive_watch_mode_callback(update, ctx)
    start_wiz.assert_awaited()
    assert state == _ws()["WATCH_CATEGORIES"]
    assert ctx.user_data["watch_create_alert"] is True

    update = _msg_update(_FREE_UID)
    ctx = _ctx(application, {"watch_create_alert": True})
    state = await _start_watch_wizard(update, ctx, "en")
    assert state == _ws()["WATCH_CATEGORIES"]
    assert ctx.user_data["watch_exclude_mature"] is True

    ctx = _ctx(
        application,
        {
            "watch_create_alert": False,
            "watch_categories": [{"id": "1", "name": "Game"}],
        },
    )
    update = _msg_update(_FREE_UID)
    with patch(
        "handlers.watch._finalize_watch_wizard",
        new=AsyncMock(return_value=ConversationHandler.END),
    ) as finalize:
        state = await _go_watch_filters_prompt(update, ctx, "en")
    assert state == _ws()["WATCH_FILTERS"]
    finalize.assert_not_awaited()


async def _smoke_wizard(db) -> None:
    import handlers.wizard as wz
    from bot import _resolve_from_topic_link
    from handlers.wizard import (
        _wz,
        cancel,
        receive_alert_type,
        receive_channel,
        receive_dest_chat,
        receive_dest_type,
        receive_ignore_keywords_global_toggle,
        start_new_subscription,
    )

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch(
        "handlers.wizard._go_alert_type_prompt",
        new=AsyncMock(return_value=_wz()["ALERT_TYPE"]),
    ):
        state = await start_new_subscription(update, ctx)
    assert state == _wz()["ALERT_TYPE"]

    import demo_mode as dm

    dm.activate(_ADMIN_UID)
    try:
        application, bot = _app(db)
        update = _msg_update(_ADMIN_UID)
        ctx = _ctx(application)
        with patch(
            "handlers.wizard._go_alert_type_prompt",
            new=AsyncMock(return_value=_wz()["ALERT_TYPE"]),
        ):
            state = await start_new_subscription(update, ctx)
        assert state == _wz()["ALERT_TYPE"]

        twitch = MagicMock()
        twitch.parse_username.return_value = "otherchan"
        twitch.get_user.return_value = {
            "id": "9",
            "login": "otherchan",
            "display_name": "O",
        }
        application, bot = _app(db, twitch=twitch)
        update = _msg_update(_ADMIN_UID, "otherchan")
        ctx = _ctx(application, {"alert_type": "end"})
        with patch(
            "handlers.wizard._show_premium_gate",
            new=AsyncMock(return_value=_wz()["PREMIUM_GATE"]),
        ) as gate:
            state = await receive_channel(update, ctx)
        assert state == _wz()["PREMIUM_GATE"]
        gate.assert_awaited()

        twitch.parse_username.return_value = "marfapr"
        twitch.get_user.return_value = {
            "id": "1",
            "login": "marfapr",
            "display_name": "M",
        }
        twitch.has_channel_schedule.return_value = True
        application, bot = _app(db, twitch=twitch)
        update = _msg_update(_ADMIN_UID, "marfapr")
        ctx = _ctx(application, {"alert_type": "upcoming"})
        with patch(
            "handlers.wizard._go_template_prompt",
            new=AsyncMock(return_value=_wz()["TEMPLATE"]),
        ) as tpl:
            state = await receive_channel(update, ctx)
        assert state == _wz()["TEMPLATE"]
        tpl.assert_awaited()
    finally:
        dm.deactivate(_ADMIN_UID)

    update, _query = _cb_update(_FREE_UID, "alert:live")
    ctx = _ctx(application)
    with patch(
        "handlers.wizard._prompt_dest_step",
        new=AsyncMock(return_value=_wz()["DEST_TYPE"]),
    ) as dest_early:
        state = await receive_alert_type(update, ctx)
    assert state == _wz()["DEST_TYPE"]
    dest_early.assert_awaited()
    assert dest_early.await_args.kwargs.get("phase") == "early"
    assert ctx.user_data["alert_type"] == "live"

    # Experiment test: skip early destination → channel prompt.
    update, _query = _cb_update(_FREE_UID, "alert:live")
    ctx = _ctx(application)
    with (
        patch(
            "handlers.wizard._wizard_skip_early_dest",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "handlers.wizard._go_channel_prompt",
            new=AsyncMock(return_value=_wz()["CHANNEL"]),
        ) as channel,
        patch(
            "handlers.wizard._prompt_dest_step",
            new=AsyncMock(return_value=_wz()["DEST_TYPE"]),
        ) as dest_early_skipped,
    ):
        state = await receive_alert_type(update, ctx)
    assert state == _wz()["CHANNEL"]
    channel.assert_awaited()
    dest_early_skipped.assert_not_awaited()
    assert ctx.user_data["alert_type"] == "live"

    twitch = MagicMock()
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {"id": "1", "login": "streamer", "display_name": "S"}
    application, bot = _app(db, twitch=twitch)
    update = _msg_update(_FREE_UID, "https://twitch.tv/streamer")
    ctx = _ctx(application, {"alert_type": "live", "notify_on_live": True})
    with patch(
        "handlers.wizard._go_template_prompt",
        new=AsyncMock(return_value=_wz()["TEMPLATE"]),
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]

    # External Kick URL on live → simplified wizard (template), no Helix lookup.
    twitch.parse_username.return_value = None
    twitch.get_user.reset_mock()
    update = _msg_update(_FREE_UID, "https://kick.com/kickstreamer")
    ctx = _ctx(application, {"alert_type": "live", "notify_on_live": True})
    with patch(
        "handlers.wizard._go_template_prompt",
        new=AsyncMock(return_value=_wz()["TEMPLATE"]),
    ) as ext_tpl:
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]
    ext_tpl.assert_awaited()
    assert ctx.user_data.get("external_stream") is True
    assert ctx.user_data.get("stream_platform") == "kick"
    assert str(ctx.user_data.get("twitch_user_id") or "").startswith("ext:kick:")
    twitch.get_user.assert_not_called()

    # External URL on non-live alert type → reject.
    update = _msg_update(_FREE_UID, "https://youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxx")
    ctx = _ctx(application, {"alert_type": "end"})
    state = await receive_channel(update, ctx)
    assert state == _wz()["CHANNEL"]
    update.effective_message.reply_text.assert_awaited()

    # Restore Twitch mock after external-only parse_username=None.
    twitch.parse_username.return_value = "streamer"
    twitch.get_user.return_value = {
        "id": "1",
        "login": "streamer",
        "display_name": "S",
    }

    group_chat_id = -100123456789
    update = _msg_update(_FREE_UID, "https://twitch.tv/streamer")
    update.effective_chat = SimpleNamespace(id=group_chat_id)
    ctx = _ctx(application, {"alert_type": "live", "notify_on_live": True})
    with patch("handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]
    update.effective_message.reply_text.assert_awaited()
    for call in bot.send_message.call_args_list:
        chat_id = call.kwargs.get("chat_id", call.args[0] if call.args else None)
        assert chat_id != _FREE_UID, "wizard must not DM user id in group chat"

    update, _query = _cb_update(_FREE_UID, "dest:channel")
    ctx = _ctx(application, {"alert_type": "live", "twitch_username": "streamer"})
    state = await receive_dest_type(update, ctx)
    assert state == _wz()["DEST_CHAT"]

    application, bot = _app(db)
    bot.get_chat = AsyncMock(side_effect=Forbidden("forbidden"))
    link = TelegramTopicLink(chat_ref="SomeGroup", thread_id=1)
    raised = False
    try:
        await _resolve_from_topic_link(bot, link)
    except Forbidden:
        raised = True
    assert raised
    assert "Forbidden" in inspect.getsource(wz._bind_telegram_dest)
    assert "Forbidden" in inspect.getsource(wz._parse_dest_input)

    application, bot = _app(db)
    bot.get_chat = AsyncMock(side_effect=Forbidden("not a member"))
    update = _msg_update(_FREE_UID, "@somechannel")
    ctx = _ctx(application, {"dest_type": "channel", "twitch_username": "x"})
    state = await receive_dest_chat(update, ctx)
    update.effective_message.reply_text.assert_awaited()
    assert state == _wz()["DEST_CHAT"]

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application, {"twitch_username": "x"})
    state = await cancel(update, ctx)
    assert state == ConversationHandler.END

    # Existing channel → dup prompt → Edit must open edit menu (no TypeError on kwargs).
    from handlers.wizard import receive_channel_dup
    from i18n import t as _t

    uid_dup = _FREE_UID + 21
    db.upsert_user(uid_dup)
    db.set_user_locale(uid_dup, "ru")
    dup_sub_id = db.add_subscription(
        owner_id=uid_dup,
        twitch_username="dupchan",
        twitch_user_id="9021",
        message_template="{username} live",
        dest_type="dm",
        chat_id=uid_dup,
        thread_id=None,
    )
    twitch = MagicMock()
    twitch.parse_username.return_value = "dupchan"
    twitch.get_user.return_value = {
        "id": "9021",
        "login": "dupchan",
        "display_name": "Dup",
    }
    twitch.is_twitch_url.return_value = False
    application, bot = _app(db, twitch=twitch)
    update = _msg_update(uid_dup, "dupchan")
    ctx = _ctx(application, {"alert_type": "live"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["CHANNEL_DUP"]
    update, query = _cb_update(uid_dup, f"dup:edit:{dup_sub_id}")
    with patch(
        "handlers.wizard.prem.advanced_mode_on",
        new=AsyncMock(return_value=False),
    ):
        state = await receive_channel_dup(update, ctx)
    assert state == ConversationHandler.END
    assert bot.send_message.await_count >= 2
    edit_texts = [
        c.args[1] if len(c.args) > 1 else c.kwargs.get("text") or ""
        for c in bot.send_message.await_args_list
    ]
    assert any("dupchan" in str(t) for t in edit_texts)
    assert any(_t("menu_subs", "ru") in str(t) for t in edit_texts)
    bot.delete_message.assert_awaited()

    # Same streamer, different alert type → no CHANNEL_DUP warning.
    uid_diff = _FREE_UID + 22
    db.upsert_user(uid_diff)
    db.set_user_locale(uid_diff, "ru")
    db.add_subscription(
        owner_id=uid_diff,
        twitch_username="difftype",
        twitch_user_id="9022",
        message_template="{username} live",
        dest_type="dm",
        chat_id=uid_diff,
        thread_id=None,
        notify_on_live=True,
        notify_on_end=False,
    )
    twitch_diff = MagicMock()
    twitch_diff.parse_username.return_value = "difftype"
    twitch_diff.get_user.return_value = {
        "id": "9022",
        "login": "difftype",
        "display_name": "Diff",
    }
    twitch_diff.is_twitch_url.return_value = False
    application, bot = _app(db, twitch=twitch_diff)
    update = _msg_update(uid_diff, "difftype")
    ctx = _ctx(application, {"alert_type": "end"})
    with patch(
        "handlers.wizard.prem.has_feature", new=AsyncMock(return_value=True)
    ):
        state = await receive_channel(update, ctx)
    assert state == _wz()["TEMPLATE"]

    # Edit mode: unchecking "use global list" must persist False (not only UI).
    uid = _FREE_UID + 20
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    sub_id = db.add_subscription(
        owner_id=uid,
        twitch_username="globtoggle",
        twitch_user_id="9020",
        message_template="{username} live",
        dest_type="dm",
        chat_id=uid,
        thread_id=None,
        use_global_ignore=True,
    )
    application, bot = _app(db)
    update, query = _cb_update(uid, "ignore_keywords:global_toggle")
    ctx = _ctx(
        application,
        {
            "wizard_edit": True,
            "edit_sub_id": sub_id,
            "use_global_ignore": True,
        },
    )
    state = await receive_ignore_keywords_global_toggle(update, ctx)
    assert state == ConversationHandler.END
    sub = db.get_subscription(sub_id, uid)
    assert sub is not None
    assert sub.use_global_ignore is False
    bot.delete_message.assert_awaited()


async def _smoke_subscriptions(db) -> None:
    from handlers.subscriptions import (
        _deliver_subs_list,
        list_subscriptions,
        open_subscriptions_menu,
        start_twitch_import,
    )

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    bot.send_message.reset_mock()
    await open_subscriptions_menu(update, ctx)
    assert (
        update.effective_message.reply_text.await_count
        + bot.send_message.await_count
        >= 1
    )

    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    bot.send_message.reset_mock()
    await list_subscriptions(update, ctx)
    assert (
        update.effective_message.reply_text.await_count
        + bot.send_message.await_count
        >= 1
    )

    # Multi-type: reply keyboard header first, type picker last (avoids mobile gap).
    uid_mt = _FREE_UID + 31
    db.upsert_user(uid_mt)
    db.set_user_locale(uid_mt, "ru")
    db.add_subscription(
        owner_id=uid_mt,
        twitch_username="livechan",
        twitch_user_id="mt1",
        message_template="live",
        dest_type="dm",
        chat_id=uid_mt,
        thread_id=None,
        notify_on_live=True,
    )
    db.add_subscription(
        owner_id=uid_mt,
        twitch_username="catchan",
        twitch_user_id="mt2",
        message_template="cat",
        dest_type="dm",
        chat_id=uid_mt,
        thread_id=None,
        notify_on_live=False,
        notify_on_category_change=True,
    )
    update = _msg_update(uid_mt)
    ctx = _ctx(application)
    bot.send_message.reset_mock()
    await list_subscriptions(update, ctx)
    from i18n import t as _t

    # Sticky main via pulse; type picker via send_message (not reply sticky submenu).
    menu_texts = [
        c.args[1] if len(c.args) > 1 else c.kwargs.get("text")
        for c in bot.send_message.await_args_list
    ]
    assert _t("list_type_pick", "ru") in menu_texts
    type_pick_cbs = [
        (b.callback_data or "")
        for c in bot.send_message.await_args_list
        for markup in (c.kwargs.get("reply_markup"),)
        if markup is not None and getattr(markup, "inline_keyboard", None)
        for row in markup.inline_keyboard
        for b in row
    ]
    # Multi-select delete stays on the list only — not on alert-type pick.
    assert "menu_subs:delete" not in type_pick_cbs
    assert any(cb.startswith("list_type:") for cb in type_pick_cbs)

    reply = MagicMock()
    reply.reply_text = AsyncMock()
    fake_sub = MagicMock()
    fake_sub.id = 1
    fake_sub.enabled = True
    fake_sub.twitch_username = "x"
    with patch(
        "handlers.subscriptions._format_subs_overview_lines",
        new=AsyncMock(return_value=(["1. x"], [fake_sub])),
    ), patch(
        "handlers.subscriptions._bot_username",
        new=AsyncMock(return_value="testbot"),
    ), patch(
        "handlers.subscriptions._subs_toggle_keyboard",
        return_value=[],
    ):
        await _deliver_subs_list(
            bot=bot,
            db=db,
            owner_id=_FREE_UID,
            lang="ru",
            subs=[],
            reply_message=reply,
        )
    reply.reply_text = AsyncMock(side_effect=Forbidden("blocked"))
    with patch(
        "handlers.subscriptions._format_subs_overview_lines",
        new=AsyncMock(return_value=(["1. x"], [fake_sub])),
    ), patch(
        "handlers.subscriptions._bot_username",
        new=AsyncMock(return_value="testbot"),
    ), patch(
        "handlers.subscriptions._subs_toggle_keyboard",
        return_value=[],
    ):
        await _deliver_subs_list(
            bot=bot,
            db=db,
            owner_id=_FREE_UID,
            lang="ru",
            subs=[fake_sub],
            reply_message=reply,
        )

    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch("config.twitch_oauth_redirect_uri", return_value=""):
        await start_twitch_import(update, ctx)
    update.effective_message.reply_text.assert_awaited()

    from bot import _save_edit_template

    sub_id = db.add_subscription(
        owner_id=_FREE_UID,
        twitch_username="chatbtn",
        twitch_user_id="9001",
        message_template="old {username}",
        dest_type="dm",
        chat_id=_FREE_UID,
        thread_id=None,
        disable_link_preview=False,
        attach_chat_button=True,
        enabled=True,
    )
    update = _msg_update(_FREE_UID, text="new {username}\nhttps://twitch.tv/{username}")
    update.effective_message.link_preview_options = None
    ctx = _ctx(application, user_data={"edit_sub_id": sub_id})
    state = await _save_edit_template(
        update, ctx, "ru", "new {username}\nhttps://twitch.tv/{username}"
    )
    assert state == ConversationHandler.END
    assert ctx.chat_data.get("_skip_twitch_link_offer_update_id") == update.update_id
    saved = db.get_subscription(sub_id, _FREE_UID)
    assert saved is not None
    assert saved.message_template.startswith("new ")
    assert saved.disable_link_preview is False


async def _smoke_subs_list_format_batch(db) -> None:
    """List format: one get_chat per unique chat_id; stable # numbers."""
    from handlers.subscriptions import (
        _format_subs_overview_lines,
        _owner_sub_numbers,
        _refresh_current_subs_list,
    )

    uid = _FREE_UID + 907
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    channel_id = -100199900907
    ids: list[int] = []
    for i in range(5):
        ids.append(
            db.add_subscription(
                owner_id=uid,
                twitch_username=f"batch{i}",
                twitch_user_id=f"batch{i}",
                message_template="{username}",
                dest_type="channel",
                chat_id=channel_id,
                thread_id=None,
                notify_on_live=True,
                enabled=True,
            )
        )
    numbers = _owner_sub_numbers(db, uid)
    assert [numbers[i] for i in ids] == list(range(1, 6))

    application, bot = _app(db)
    application.bot_data["bot_username"] = "testbot"
    chat = SimpleNamespace(
        title="Batch Channel",
        username=None,
        first_name=None,
        last_name=None,
    )
    bot.get_chat = AsyncMock(return_value=chat)
    subs = [s for s in db.get_subscriptions_by_owner(uid) if s.id in set(ids)]
    lines, ordered = await _format_subs_overview_lines(
        bot, db, uid, "ru", subs=subs
    )
    assert bot.get_chat.await_count == 1
    assert bot.get_chat.await_args.args[0] == channel_id
    assert len(lines) == 5
    assert len(ordered) == 5
    for i, line in enumerate(lines, 1):
        assert f"#{i}" in line
        assert "Batch Channel" in line

    # Refresh rebuilds from one owner load (ids order preserved).
    pages = [("header\n" + "\n\n".join(lines), ordered)]
    ctx = _ctx(application, user_data={"list_pages": pages, "list_page": 0})
    _update, query = _cb_update(uid, "toggle:noop")
    await _refresh_current_subs_list(
        bot=bot, query=query, context=ctx, db=db, owner_id=uid, lang="ru"
    )
    assert isinstance(ctx.user_data.get("list_pages"), list)
    assert len(ctx.user_data["list_pages"]) >= 1
    # Fresh cache per format call → one more get_chat on refresh.
    assert bot.get_chat.await_count == 2


async def _smoke_premium_and_menus(db) -> None:
    from bot import (
        on_premium_callback_router,
        open_premium_from_settings,
        precheckout_premium_router,
        successful_premium_payment_router,
    )
    from handlers.admin_stats import admin_show_stats
    from handlers.alert_history import show_alert_history
    from handlers.broadcast import admin_broadcast_start, admin_select_type
    from handlers.partner import open_partner_menu
    from premium_handlers import (
        on_premium_callback,
        precheckout_premium,
        successful_premium_payment,
    )

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch("premium_handlers.open_premium_menu", new=AsyncMock()) as m:
        await open_premium_from_settings(update, ctx)
        m.assert_awaited()
    update2, _query = _cb_update(_FREE_UID, "prem:x")
    with patch("premium_handlers.on_premium_callback", new=AsyncMock()) as m:
        await on_premium_callback_router(update2, ctx)
        m.assert_awaited()
    with patch("premium_handlers.precheckout_premium", new=AsyncMock()) as m:
        await precheckout_premium_router(update2, ctx)
        m.assert_awaited()
    with patch(
        "premium_handlers.successful_premium_payment", new=AsyncMock()
    ) as m:
        await successful_premium_payment_router(update2, ctx)
        m.assert_awaited()

    application, bot = _app(db)
    payload = prem.invoice_payload(_FREE_UID, "month")
    pq = MagicMock()
    pq.invoice_payload = payload
    pq.answer = AsyncMock()
    update = MagicMock()
    update.pre_checkout_query = pq
    update.effective_user = SimpleNamespace(id=_FREE_UID, is_bot=False)
    ctx = _ctx(application)
    await precheckout_premium(update, ctx)
    pq.answer.assert_awaited()

    for i, kind in enumerate(("month", "year", "life")):
        # Stable uids — do not use hash(): PYTHONHASHSEED can collide with _FREE_UID.
        uid = _FREE_UID + 50 + i
        db.upsert_user(uid)
        db.set_user_locale(uid, "ru")
        payload = prem.invoice_payload(uid, kind)
        payment = SimpleNamespace(
            invoice_payload=payload,
            telegram_payment_charge_id=f"chg_{kind}",
            total_amount=100,
            subscription_expiration_date=None,
        )
        msg = MagicMock()
        msg.successful_payment = payment
        msg.reply_text = AsyncMock()
        update = MagicMock()
        update.message = msg
        update.effective_user = SimpleNamespace(id=uid, is_bot=False)
        ctx = _ctx(application)
        await successful_premium_payment(update, ctx)

    # Plans/trial need ≥1 delivered alert (conversion gate).
    for _uid in (_FREE_UID, _FREE_UID + 7):
        db.upsert_user(_uid)
        db.set_user_locale(_uid, "ru")
        db.add_alert_history(
            _uid,
            subscription_id=None,
            twitch_username="smoke",
            alert_type="live",
            message_text="smoke alert",
        )

    # Trial confirm callback
    update, query = _cb_update(_FREE_UID + 7, "premium:trial_confirm")
    ctx = _ctx(application)
    await on_premium_callback(update, ctx)
    query.answer.assert_awaited()

    # Invoice link failure soft path
    update, query = _cb_update(_FREE_UID, "premium:month_sub")
    ctx = _ctx(application)
    bot = application.bot
    bot.create_invoice_link = AsyncMock(side_effect=RuntimeError("no stars"))
    query.get_bot = MagicMock(return_value=bot)
    await on_premium_callback(update, ctx)
    query.edit_message_text.assert_awaited()

    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    await open_partner_menu(update, ctx)
    application.bot.send_message.assert_awaited()

    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch(
        "handlers.alert_history.prem.has_feature",
        new=AsyncMock(return_value=False),
    ):
        await show_alert_history(update, ctx)
    update.effective_message.reply_text.assert_awaited()

    application, bot = _app(db)
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    with patch("handlers.broadcast._can_use_admin_tools", return_value=False):
        state = await admin_broadcast_start(update, ctx)
    assert state == ConversationHandler.END
    update = _msg_update(_ADMIN_UID)
    ctx = _ctx(application)
    with patch("handlers.broadcast._can_use_admin_tools", return_value=True):
        state = await admin_broadcast_start(update, ctx)
    assert state != ConversationHandler.END

    update, _query = _cb_update(_ADMIN_UID, "admin:bot_update")
    ctx = _ctx(application)
    with patch("handlers.broadcast._is_admin", return_value=True):
        state = await admin_select_type(update, ctx)
    assert state != ConversationHandler.END
    assert ctx.user_data.get("admin_msg_type") == "bot_update"

    update = _msg_update(_ADMIN_UID)
    ctx = _ctx(application)
    with (
        patch("handlers.admin_stats._can_use_admin_tools", return_value=True),
        # Live Max autopick hangs self_check when laptop .env has MAX_*.
        patch("max_bot.fetch_official_channel_subscribers", return_value=42),
    ):
        await admin_show_stats(update, ctx)
    application.bot.send_message.assert_awaited()


async def _smoke_delivery_and_helpers(db) -> None:
    from bot_helpers import _pulse_wizard_keyboard
    from handlers.delivery import (
        _is_bot_pin_service_message,
        _is_chat_unreachable_error,
        _is_user_blocked_error,
        _mark_destination_unreachable,
        _resolve_chat_display_name,
        _send_notification,
        delete_bot_pin_service_message,
    )
    from handlers.notifications import check_schedule_reminders
    from telegram.error import BadRequest, Forbidden

    assert _is_user_blocked_error(Forbidden("Forbidden: bot was blocked by the user"))
    assert _is_user_blocked_error(BadRequest("User not found"))
    assert _is_chat_unreachable_error(BadRequest("Chat not found"))
    assert _is_chat_unreachable_error(
        Forbidden("Forbidden: bot is not a member of the channel chat")
    )
    from handlers.delivery import (
        _is_topic_closed_error,
        _run_with_closed_topic_retry,
        _send_test,
        test_fail_user_text,
    )

    assert _is_topic_closed_error(BadRequest("Topic_closed"))
    assert not _is_chat_unreachable_error(BadRequest("Topic_closed"))
    assert "закрыта" in test_fail_user_text(BadRequest("Topic_closed"), "ru").lower()
    assert "closed" in test_fail_user_text(BadRequest("Topic_closed"), "en").lower()
    assert "управл" in test_fail_user_text(BadRequest("Topic_closed"), "ru").lower()
    assert "manage topics" in test_fail_user_text(BadRequest("Topic_closed"), "en").lower()
    assert "прав" in test_fail_user_text(Forbidden("no rights"), "ru").lower()

    # Closed topic: reopen → send → close (General = thread 1).
    topic_bot = AsyncMock()
    calls: list[str] = []

    async def _closed_then_ok():
        calls.append("send")
        if calls.count("send") == 1:
            raise BadRequest("Topic_closed")
        return "ok"

    topic_bot.reopen_general_forum_topic = AsyncMock()
    topic_bot.close_general_forum_topic = AsyncMock()
    assert await _run_with_closed_topic_retry(topic_bot, -1001, 1, _closed_then_ok) == "ok"
    topic_bot.reopen_general_forum_topic.assert_awaited_once_with(chat_id=-1001)
    topic_bot.close_general_forum_topic.assert_awaited_once_with(chat_id=-1001)
    assert calls == ["send", "send"]

    # Non-general topic uses reopen/close_forum_topic.
    topic_bot2 = AsyncMock()
    topic_bot2.reopen_forum_topic = AsyncMock()
    topic_bot2.close_forum_topic = AsyncMock()
    n = {"i": 0}

    async def _closed_then_ok2():
        n["i"] += 1
        if n["i"] == 1:
            raise BadRequest("Bad Request: TOPIC_CLOSED")
        return "ok2"

    assert await _run_with_closed_topic_retry(topic_bot2, -1002, 42, _closed_then_ok2) == "ok2"
    topic_bot2.reopen_forum_topic.assert_awaited_once_with(
        chat_id=-1002, message_thread_id=42
    )
    topic_bot2.close_forum_topic.assert_awaited_once_with(
        chat_id=-1002, message_thread_id=42
    )

    # Reopen denied → original Topic_closed propagates; no close.
    topic_bot3 = AsyncMock()
    topic_bot3.reopen_forum_topic = AsyncMock(
        side_effect=Forbidden("not enough rights")
    )
    topic_bot3.close_forum_topic = AsyncMock()

    async def _always_closed():
        raise BadRequest("Topic_closed")

    try:
        await _run_with_closed_topic_retry(topic_bot3, -1003, 7, _always_closed)
        raise AssertionError("expected Topic_closed")
    except BadRequest as exc:
        assert _is_topic_closed_error(exc)
    topic_bot3.close_forum_topic.assert_not_awaited()

    # _send_test uses the same reopen→send→close path.
    test_bot = AsyncMock()
    send_n = {"i": 0}

    async def _send_msg(**kwargs):
        send_n["i"] += 1
        if send_n["i"] == 1:
            raise BadRequest("Topic_closed")
        return SimpleNamespace(message_id=1)

    test_bot.send_message = AsyncMock(side_effect=_send_msg)
    test_bot.reopen_forum_topic = AsyncMock()
    test_bot.close_forum_topic = AsyncMock()
    assert await _send_test(test_bot, -1004, 9, "probe") is None
    test_bot.reopen_forum_topic.assert_awaited_once()
    test_bot.close_forum_topic.assert_awaited_once()
    assert test_bot.send_message.await_count == 2

    from handlers.delivery import (
        delete_bot_topic_toggle_service_message,
        reset_pending_topic_svc_deletes,
        _flush_pending_topic_svc_deletes,
        _pending_topic_svc_deletes,
    )

    reset_pending_topic_svc_deletes()
    topic_svc_bot = AsyncMock()
    topic_svc_bot.id = 42
    topic_svc_bot.delete_message = AsyncMock()
    app_topic, _ = _app(db)
    app_topic.bot = topic_svc_bot
    ctx_topic = _ctx(app_topic)

    # Our reopen service line → delete immediately.
    reopen_msg = SimpleNamespace(
        forum_topic_reopened=object(),
        forum_topic_closed=None,
        from_user=SimpleNamespace(id=42),
        chat_id=-1001,
        message_id=501,
        message_thread_id=30,
    )
    upd_reopen = MagicMock()
    upd_reopen.effective_message = reopen_msg
    with patch(
        "handlers.delivery.delete_chat_message", new_callable=AsyncMock
    ) as del_reopen:
        await delete_bot_topic_toggle_service_message(upd_reopen, ctx_topic)
        del_reopen.assert_awaited_once()
        assert del_reopen.await_args.kwargs.get("kind") == "bot_own"

    # Close delete fails → stash; flush after reopen clears it.
    reset_pending_topic_svc_deletes()
    close_msg = SimpleNamespace(
        forum_topic_reopened=None,
        forum_topic_closed=object(),
        from_user=SimpleNamespace(id=42),
        chat_id=-1001,
        message_id=502,
        message_thread_id=30,
    )
    upd_close = MagicMock()
    upd_close.effective_message = close_msg
    with patch(
        "handlers.delivery.delete_chat_message",
        new=AsyncMock(side_effect=BadRequest("message can't be deleted")),
    ):
        await delete_bot_topic_toggle_service_message(upd_close, ctx_topic)
    assert (-1001, 30) in _pending_topic_svc_deletes
    assert 502 in _pending_topic_svc_deletes[(-1001, 30)]

    with patch(
        "handlers.delivery.delete_chat_message", new_callable=AsyncMock
    ) as del_flush:
        await _flush_pending_topic_svc_deletes(topic_svc_bot, -1001, 30)
        del_flush.assert_awaited()
    assert (-1001, 30) not in _pending_topic_svc_deletes

    # Foreign admin close/reopen — ignore.
    foreign_close = SimpleNamespace(
        forum_topic_reopened=None,
        forum_topic_closed=object(),
        from_user=SimpleNamespace(id=999),
        chat_id=-1001,
        message_id=503,
        message_thread_id=30,
    )
    upd_foreign = MagicMock()
    upd_foreign.effective_message = foreign_close
    with patch(
        "handlers.delivery.delete_chat_message", new_callable=AsyncMock
    ) as del_foreign:
        await delete_bot_topic_toggle_service_message(upd_foreign, ctx_topic)
        del_foreign.assert_not_awaited()

    reset_pending_topic_svc_deletes()

    # Pin service-message cleanup: delete «bot pinned a …» when we pinned.
    bot_id = 42
    pinned_content = SimpleNamespace(message_id=100, from_user=SimpleNamespace(id=bot_id))
    svc_from_bot = SimpleNamespace(
        pinned_message=pinned_content,
        from_user=SimpleNamespace(id=bot_id),
        chat_id=-1001,
        message_id=101,
    )
    assert _is_bot_pin_service_message(svc_from_bot, bot_id, db) is True
    foreign = SimpleNamespace(
        pinned_message=SimpleNamespace(
            message_id=200, from_user=SimpleNamespace(id=999)
        ),
        from_user=SimpleNamespace(id=999),
        chat_id=-1001,
        message_id=201,
    )
    assert _is_bot_pin_service_message(foreign, bot_id, db) is False
    app, bot = _app(db)
    bot.id = bot_id
    bot.delete_message = AsyncMock()
    ctx = _ctx(app)
    update = MagicMock()
    update.effective_message = svc_from_bot
    await delete_bot_pin_service_message(update, ctx)
    bot.delete_message.assert_awaited_once_with(
        chat_id=-1001, message_id=101
    )
    bot.delete_message.reset_mock()
    update.effective_message = foreign
    await delete_bot_pin_service_message(update, ctx)
    bot.delete_message.assert_not_awaited()
    # Channel: no from_user on service post — match stored pinned_message_id.
    pin_chat_id = -1001936914999
    pin_sub_id = db.add_subscription(
        _FREE_UID,
        "streamer",
        "tw1",
        "{username} live",
        "channel",
        pin_chat_id,
        None,
        pin_message=True,
    )
    db.set_pinned_message_id(pin_sub_id, 300)
    channel_svc = SimpleNamespace(
        pinned_message=SimpleNamespace(message_id=300, from_user=None),
        from_user=None,
        chat_id=pin_chat_id,
        message_id=301,
    )
    assert _is_bot_pin_service_message(channel_svc, bot_id, db) is True
    update.effective_message = channel_svc
    await delete_bot_pin_service_message(update, ctx)
    bot.delete_message.assert_awaited_once_with(
        chat_id=pin_chat_id, message_id=301
    )

    bot = AsyncMock()
    bot.send_message = AsyncMock(side_effect=Forbidden("blocked"))
    await _pulse_wizard_keyboard(bot, _FREE_UID, "ru")

    bot = AsyncMock()
    bot.get_chat = AsyncMock(side_effect=Forbidden("nope"))
    sub = SimpleNamespace(chat_id=-1001, dest_type="channel")
    name = await _resolve_chat_display_name(bot, sub)
    assert name == "-1001"

    channel_id = -1001936914060
    sub_id = db.add_subscription(
        _FREE_UID,
        "streamer",
        "tw1",
        "{username} live",
        "channel",
        channel_id,
        None,
    )
    dm_sub_id = db.add_subscription(
        _FREE_UID,
        "streamer",
        "tw1",
        "{username} live",
        "dm",
        _FREE_UID,
        None,
    )
    channel_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == sub_id)
    dm_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == dm_sub_id)

    bot = AsyncMock()
    bot.send_message = AsyncMock(
        side_effect=Forbidden("Forbidden: bot is not a member of the channel chat")
    )
    bot.send_photo = AsyncMock(
        side_effect=Forbidden("Forbidden: bot is not a member of the channel chat")
    )
    ok = await _send_notification(bot, db, channel_sub, "hi")
    assert ok is False
    assert db.is_chat_unreachable(channel_id) is True
    channel_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == sub_id)
    assert channel_sub.enabled is False
    assert channel_sub.delivery_paused is True
    bot.send_message.reset_mock()
    bot.send_photo.reset_mock()
    # Paused sub is no longer returned by get_enabled; direct send also skips.
    skipped = await _send_notification(bot, db, channel_sub, "hi again")
    assert skipped is True
    bot.send_message.assert_not_awaited()
    bot.send_photo.assert_not_awaited()

    from handlers.delivery import clear_chat_unreachable, apply_user_blocked

    clear_chat_unreachable(db, channel_id)
    channel_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == sub_id)
    assert channel_sub.delivery_paused is False
    assert channel_sub.enabled is True

    # Successful group/channel delivery writes ops-only log (not user alert_history).
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=77))
    bot.send_photo = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    ok_ch = await _send_notification(bot, db, channel_sub, "channel delivered")
    assert ok_ch is True
    ch_logs = db.list_alert_delivery_log(owner_id=_FREE_UID)
    assert len(ch_logs) == 1
    assert ch_logs[0].dest_type == "channel"
    assert ch_logs[0].chat_id == channel_id
    assert ch_logs[0].message_id == 77
    assert all(h.subscription_id != sub_id for h in db.list_alert_history(_FREE_UID))
    # Channel/group sends always store last_message_id (for same-streamer delete).
    channel_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == sub_id)
    assert channel_sub.last_message_id == 77

    # delete_previous removes prior alerts for the same streamer only (any template).
    from handlers.delivery import _delete_previous_before_send

    del_chat = -1001936914077
    marfa_a = db.add_subscription(
        _FREE_UID,
        "marfapr",
        "tu_marfa",
        "tpl1 {username}",
        "channel",
        del_chat,
        None,
        delete_previous=False,
    )
    marfa_b = db.add_subscription(
        _FREE_UID,
        "marfapr",
        "tu_marfa",
        "tpl2 {username}",
        "channel",
        del_chat,
        None,
        delete_previous=True,
        delete_other_alerts=False,
    )
    stop_b = db.add_subscription(
        _FREE_UID,
        "stopgame",
        "tu_stop",
        "tpl2 {username}",
        "channel",
        del_chat,
        None,
        delete_previous=True,
        delete_other_alerts=False,
    )
    db.set_last_message_id(marfa_a, 501)
    db.set_last_message_id(marfa_b, 502, companion_message_id=503)
    db.set_last_message_id(stop_b, 601)
    marfa_b_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == marfa_b)
    stop_b_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == stop_b)
    def _deleted_message_ids(mock_bot) -> list[int]:
        out: list[int] = []
        for c in mock_bot.delete_message.await_args_list:
            mid = c.kwargs.get("message_id")
            if mid is None and len(c.args) >= 2:
                mid = c.args[1]
            out.append(mid)
        return out

    bot = AsyncMock()
    bot.delete_message = AsyncMock(return_value=True)
    await _delete_previous_before_send(bot, db, marfa_b_sub)
    assert sorted(_deleted_message_ids(bot)) == [501, 502, 503]
    marfa_a_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == marfa_a)
    assert marfa_a_sub.last_message_id is None
    stop_still = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == stop_b)
    assert stop_still.last_message_id == 601

    bot.delete_message.reset_mock()
    await _delete_previous_before_send(bot, db, stop_b_sub)
    assert _deleted_message_ids(bot) == [601]
    marfa_b_after = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == marfa_b)
    # stopgame must not clear marfapr ids; own mid is not nulled by the helper.
    assert marfa_b_after.last_message_id == 502
    assert marfa_a_sub.last_message_id is None

    apply_user_blocked(db, _FREE_UID)
    dm_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == dm_sub_id)
    assert dm_sub.enabled is False and dm_sub.delivery_paused is True
    bot.send_message.reset_mock()
    skipped_dm = await _send_notification(bot, db, dm_sub, "dm hi")
    assert skipped_dm is True
    bot.send_message.assert_not_awaited()
    from handlers.delivery import clear_user_blocked

    clear_user_blocked(db, _FREE_UID)
    dm_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == dm_sub_id)
    assert dm_sub.delivery_paused is False
    assert dm_sub.enabled is True

    from outbound_messages import note_outbound

    db.set_user_start_arg(_FREE_UID, "referral")
    note_outbound(_FREE_UID, "welcome_demo")
    with patch("handlers.delivery.analytics.capture") as capture:
        _mark_destination_unreachable(
            db, dm_sub, Forbidden("Forbidden: bot was blocked by the user")
        )
    assert db.is_bot_blocked(_FREE_UID) is True
    capture.assert_called_once()
    assert capture.call_args.args[1] == "bot_blocked"
    assert capture.call_args.args[2]["source"] == "delivery"
    assert capture.call_args.args[2]["dest_type"] == "dm"
    assert "active_subs" in capture.call_args.args[2]
    props = capture.call_args.args[2]
    assert "had_alert_ever" in props
    assert "from_import" in props
    assert "welcome_seed_only" in props
    assert "minutes_since_first_start" in props
    assert props["start_arg"] == "referral"
    assert props["last_bot_message_kind"] == "welcome_demo"
    assert props["seconds_since_last_bot_message"] >= 0
    assert props["onboarding_step"] in {
        "language_pick",
        "welcome",
        "demo_paused",
        "alerts_paused",
        "demo_enabled",
        "alerts_enabled",
        "active",
    }
    clear_user_blocked(db, _FREE_UID)
    db.set_chat_unreachable(channel_id, False)

    # Successful DM delivery records alert_sent for churn analysis.
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=99))
    bot.send_photo = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    dm_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == dm_sub_id)
    with patch("handlers.delivery.analytics.capture") as capture:
        ok_dm = await _send_notification(bot, db, dm_sub, "dm delivered")
    assert ok_dm is True
    alert_calls = [c for c in capture.call_args_list if c.args[1] == "alert_sent"]
    assert len(alert_calls) == 1
    assert alert_calls[0].args[2]["alert_type"] == "live"
    assert alert_calls[0].args[2]["dest_type"] == "dm"
    dm_sub = next(s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == dm_sub_id)
    assert dm_sub.last_message_id == 99
    sent_kwargs = bot.send_message.await_args.kwargs
    pause_markup = sent_kwargs.get("reply_markup")
    assert pause_markup is not None
    pause_cbs = [
        (b.callback_data or "")
        for row in pause_markup.inline_keyboard
        for b in row
    ]
    assert any(cb == f"alert_pause:{dm_sub_id}" for cb in pause_cbs)

    # alert_sent must cover channels/groups too; a DM-only capture dropped
    # every channel alert from the statistics.
    channel_sub = next(
        s for s in db.get_subscriptions_by_owner(_FREE_UID) if s.id == sub_id
    )
    bot = AsyncMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=123))
    bot.send_photo = AsyncMock()
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))
    with patch("handlers.delivery.analytics.capture") as capture:
        ok_ch_again = await _send_notification(bot, db, channel_sub, "channel delivered")
    assert ok_ch_again is True
    ch_alert_calls = [c for c in capture.call_args_list if c.args[1] == "alert_sent"]
    assert len(ch_alert_calls) == 1
    assert ch_alert_calls[0].args[2]["dest_type"] == "channel"
    assert ch_alert_calls[0].args[2]["alert_type"] == "live"
    assert ch_alert_calls[0].args[2]["subscription_id"] == sub_id

    application, bot = _app(db)
    ctx = _ctx(application)
    ctx.job = None
    # empty due set — should return without crash
    await check_schedule_reminders(ctx)

    # Upcoming reminder must pass schedule category game_id into render
    # so {game_description} resolves (not left as "—").
    from datetime import datetime, timedelta, timezone

    sched_uid = _FREE_UID + 40
    db.upsert_user(sched_uid)
    db.set_user_locale(sched_uid, "en")
    # Topics intro is a one-shot DM after the first alert; mark it so this
    # smoke asserts the reminder text, not the topics opt-in prompt.
    db.mark_topics_intro_sent(sched_uid)
    remind_sub_id = db.add_subscription(
        sched_uid,
        "marfapr",
        "tw_sched_desc",
        "Through {minutes}\n{game}\n{game_description}",
        "dm",
        sched_uid,
        None,
    )
    assert db.update_subscription(
        remind_sub_id,
        sched_uid,
        notify_on_live=False,
        schedule_reminder_minutes=60,
        schedule_reminder_configured=True,
    )
    start_iso = (
        datetime.now(timezone.utc) + timedelta(minutes=28)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    twitch_sched = MagicMock()
    twitch_sched.get_channel_schedule = MagicMock(
        return_value={
            "vacation": None,
            "segments": [
                {
                    "id": "seg-atom",
                    "title": "stream",
                    "start_time": start_iso,
                    "canceled_until": None,
                    "category": {"id": "493057", "name": "ATOM RPG"},
                }
            ],
        }
    )
    twitch_sched.vacation_active = MagicMock(return_value=False)
    twitch_sched.resolve_game_description = MagicMock(
        return_value="Post-apocalyptic RPG set in the Soviet Union."
    )
    twitch_sched._igdb_db = db
    application.bot_data["twitch"] = twitch_sched
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=42))
    bot.send_photo = AsyncMock()
    ctx = _ctx(application)
    ctx.job = None
    await check_schedule_reminders(ctx)
    twitch_sched.get_channel_schedule.assert_called()
    sched_kwargs = twitch_sched.get_channel_schedule.call_args.kwargs
    assert "stop_before" in sched_kwargs
    assert isinstance(sched_kwargs["stop_before"], str)
    assert sched_kwargs["stop_before"].endswith("Z")
    twitch_sched.resolve_game_description.assert_called()
    assert twitch_sched.resolve_game_description.call_args.args[0] == "493057"
    # Reminder may be followed by one-shot premium trial offer DM.
    sent_texts = [
        str(c.kwargs.get("text") or "") for c in bot.send_message.await_args_list
    ]
    assert any("ATOM RPG" in text for text in sent_texts)
    assert any("Post-apocalyptic RPG" in text for text in sent_texts)
    reminder_text = next(t for t in sent_texts if "ATOM RPG" in t)
    assert "—" not in reminder_text

    # No Helix category → {game} uses segment title as on the Twitch schedule.
    title_only_uid = _FREE_UID + 41
    db.upsert_user(title_only_uid)
    db.set_user_locale(title_only_uid, "ru")
    db.mark_topics_intro_sent(title_only_uid)
    title_sub_id = db.add_subscription(
        title_only_uid,
        "marfapr",
        "tw_sched_title",
        "Через {minutes} минут\n\nСтрим по {game}\n\nhttps://twitch.tv/marfapr",
        "dm",
        title_only_uid,
        None,
    )
    assert db.update_subscription(
        title_sub_id,
        title_only_uid,
        notify_on_live=False,
        schedule_reminder_minutes=30,
        schedule_reminder_configured=True,
    )
    title_start = (
        datetime.now(timezone.utc) + timedelta(minutes=28)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    twitch_title = MagicMock()
    twitch_title.get_channel_schedule = MagicMock(
        return_value={
            "vacation": None,
            "segments": [
                {
                    "id": "seg-vakhta",
                    "title": "Вахта Хоррор",
                    "start_time": title_start,
                    "canceled_until": None,
                    "category": None,
                }
            ],
        }
    )
    twitch_title.vacation_active = MagicMock(return_value=False)
    twitch_title.resolve_game_description = MagicMock(return_value="")
    application.bot_data["twitch"] = twitch_title
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=43))
    bot.send_photo = AsyncMock()
    ctx = _ctx(application)
    ctx.job = None
    await check_schedule_reminders(ctx)
    title_texts = [
        str(c.kwargs.get("text") or "") for c in bot.send_message.await_args_list
    ]
    assert any("Стрим по Вахта Хоррор" in t for t in title_texts)
    assert not any("Стрим по —" in t for t in title_texts)

    # Block repeats: same calendar day + new segment id → no second send.
    for prior_id in (remind_sub_id, title_sub_id):
        prior = db.get_subscription_by_id(prior_id)
        if prior is not None:
            db.update_subscription(
                prior_id, prior.owner_id, schedule_reminder_minutes=0
            )
    block_uid = _FREE_UID + 43
    db.upsert_user(block_uid)
    db.set_user_locale(block_uid, "en")
    db.mark_topics_intro_sent(block_uid)
    block_sub_id = db.add_subscription(
        block_uid,
        "marfapr",
        "tw_sched_block",
        "Remind {minutes}",
        "dm",
        block_uid,
        None,
    )
    assert db.update_subscription(
        block_sub_id,
        block_uid,
        notify_on_live=False,
        schedule_reminder_minutes=60,
        schedule_reminder_configured=True,
        schedule_reminder_block_repeats=True,
    )
    block_start = (
        datetime.now(timezone.utc) + timedelta(minutes=20)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    twitch_block = MagicMock()
    twitch_block.get_channel_schedule = MagicMock(
        return_value={
            "vacation": None,
            "broadcaster_timezone": "UTC",
            "segments": [
                {
                    "id": "seg-day-a",
                    "title": "first",
                    "start_time": block_start,
                    "canceled_until": None,
                    "category": {"id": "1", "name": "Game"},
                }
            ],
        }
    )
    twitch_block.vacation_active = MagicMock(return_value=False)
    twitch_block.resolve_game_description = MagicMock(return_value="")
    application.bot_data["twitch"] = twitch_block
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=44))
    bot.send_photo = AsyncMock()
    ctx = _ctx(application)
    ctx.job = None
    await check_schedule_reminders(ctx)
    # Reminder (+ optional one-shot trial offer after first alert).
    assert bot.send_message.await_count >= 1
    assert any(
        "Remind" in str(c.kwargs.get("text") or "")
        for c in bot.send_message.await_args_list
    )
    block_sub = db.get_subscription(block_sub_id, block_uid)
    assert block_sub is not None
    assert block_sub.last_schedule_reminder_segment_id == "seg-day-a"
    assert block_sub.last_schedule_reminder_day
    twitch_block.get_channel_schedule = MagicMock(
        return_value={
            "vacation": None,
            "broadcaster_timezone": "UTC",
            "segments": [
                {
                    "id": "seg-day-b",
                    "title": "reschedule",
                    "start_time": block_start,
                    "canceled_until": None,
                    "category": {"id": "1", "name": "Game"},
                }
            ],
        }
    )
    bot.send_message.reset_mock()
    await check_schedule_reminders(ctx)
    assert bot.send_message.await_count == 0

    # error_handler: blocked-user Forbidden is expected noise (not PostHog).
    from bot import error_handler

    clear_user_blocked(db, _FREE_UID)
    assert db.is_bot_blocked(_FREE_UID) is False
    update = _msg_update(_FREE_UID)
    ctx = _ctx(application)
    ctx.error = Forbidden("Forbidden: bot was blocked by the user")
    with patch("bot.analytics.capture_exception") as capture_exc, patch(
        "handlers.delivery.analytics.capture"
    ) as capture_block:
        await error_handler(update, ctx)
    capture_exc.assert_not_called()
    assert db.is_bot_blocked(_FREE_UID) is True
    capture_block.assert_called_once()
    assert capture_block.call_args.args[1] == "bot_blocked"
    assert capture_block.call_args.args[2]["source"] == "handler"
    clear_user_blocked(db, _FREE_UID)

    # Non-blocked Forbidden still goes to PostHog.
    ctx.error = Forbidden("Forbidden: bot is not a member of the channel chat")
    with patch("bot.analytics.capture_exception") as capture_exc:
        await error_handler(update, ctx)
    capture_exc.assert_called_once()

    # Manual alert HTML mode follows the text just sent, not the stored template.
    from handlers.manual_alerts import receive_manual_alert_text

    man_uid = _FREE_UID + 70
    db.upsert_user(man_uid)
    db.set_user_locale(man_uid, "ru")
    plain_sub_id = db.add_subscription(
        man_uid,
        # Non-promo streamer: keeps the user unentitled so typed HTML stays on
        # the classic ParseMode.HTML path (no Rich Markdown auto-conversion).
        "smoke_manual",
        "tw_manual_plain",
        "{username} live",
        "dm",
        man_uid,
        None,
        manual_template=True,
    )
    html_sub_id = db.add_subscription(
        man_uid,
        "smoke_manual",
        "tw_manual_html",
        "<b>{username}</b> live",
        "dm",
        man_uid,
        None,
        manual_template=True,
    )
    application, bot = _app(db)
    application.bot_data["twitch"] = None
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="testbot"))

    async def _manual_send(sub_id: int, typed: str, marker: str):
        db.save_manual_alert_request(man_uid, sub_id, "live")
        update = _msg_update(man_uid, typed)
        update.effective_message.entities = []
        update.effective_message.caption = None
        update.effective_message.caption_entities = []
        update.effective_message.photo = None
        bot.send_message.reset_mock()
        try:
            await receive_manual_alert_text(update, _ctx(application))
        except ApplicationHandlerStop:
            pass
        alert_calls = [
            c
            for c in bot.send_message.await_args_list
            if c.kwargs.get("chat_id") == man_uid
            and marker in str(c.kwargs.get("text") or "")
        ]
        assert alert_calls, bot.send_message.await_args_list
        return alert_calls[0].kwargs

    html_kwargs = await _manual_send(plain_sub_id, "<b>live now</b>", "<b>live now</b>")
    assert html_kwargs.get("parse_mode") == ParseMode.HTML

    plain_kwargs = await _manual_send(html_sub_id, "plain live", "plain live")
    assert not plain_kwargs.get("parse_mode")

    # End-only manual reply fills the recap from the stored end poll snapshot.
    from handlers.delivery import _stream_dict_from_vod
    from handlers.manual_alerts import request_manual_alert_text
    from i18n import format_duration_hm

    end_sub_id = db.add_subscription(
        man_uid,
        "marfapr",
        "tw_manual_end",
        "{username} ended",
        "dm",
        man_uid,
        None,
        manual_template=True,
        end_stream_stats=True,
        notify_on_live=False,
        notify_on_end=True,
    )
    end_sub = db.get_subscription(end_sub_id, man_uid)
    vod_standin = _stream_dict_from_vod(
        {"stream_id": "vod_sid", "created_at": "2026-12-20T10:00:00Z"},
        login="marfapr",
    )
    assert vod_standin.get("viewer_count") == 0
    application.bot_data["twitch"] = MagicMock()

    async def _manual_end_reply(typed: str) -> str:
        update = _msg_update(man_uid, typed)
        update.effective_message.entities = []
        update.effective_message.caption = None
        update.effective_message.caption_entities = []
        update.effective_message.photo = None
        bot.send_message.reset_mock()
        with patch(
            "handlers.delivery.resolve_setup_test_stream",
            AsyncMock(return_value=dict(vod_standin)),
        ):
            try:
                await receive_manual_alert_text(update, _ctx(application))
            except ApplicationHandlerStop:
                pass
        alert_calls = [
            str(c.kwargs.get("text") or "")
            for c in bot.send_message.await_args_list
            if c.kwargs.get("chat_id") == man_uid
            and typed in str(c.kwargs.get("text") or "")
        ]
        assert alert_calls, bot.send_message.await_args_list
        return alert_calls[0]

    end_stream = {
        "id": "end_sid_1",
        "user_login": "marfapr",
        "user_name": "marfapr",
        "game_name": "Chess",
        "title": "Ended",
        "started_at": "2026-12-24T10:00:00Z",
        "ended_at": "2026-12-24T12:05:00Z",
        "viewer_count": 40,
        "viewer_peak": 80,
        "viewer_avg": 25,
        "access_token": "secret",
    }
    await request_manual_alert_text(
        bot, db, end_sub, "end", event_key="end_sid_1", stream=end_stream
    )
    pending_end = db.get_manual_alert_request(man_uid)
    assert pending_end and "access_token" not in pending_end["stream_snapshot"]
    end_text = await _manual_end_reply("stream over")
    for num in ("40", "80", "25", "125", format_duration_hm(125, "ru")):
        assert num in end_text, end_text
    assert ": 0" not in end_text, end_text

    # No snapshot: the archive stand-in must not publish viewers 0.
    db.save_manual_alert_request(man_uid, end_sub_id, "end", event_key="end_sid_2")
    no_snap_text = await _manual_end_reply("no snapshot end")
    assert ": 0" not in no_snap_text, no_snap_text

    # Blocked owner: the template prompt marks the user blocked, not just warns.
    bot.send_message.side_effect = Forbidden(
        "Forbidden: bot was blocked by the user"
    )
    await request_manual_alert_text(
        bot, db, end_sub, "end", force=True, event_key="end_sid_3"
    )
    assert db.is_bot_blocked(man_uid) is True
    bot.send_message.side_effect = None
    clear_user_blocked(db, man_uid)


async def _smoke_group_chat_replies(db) -> None:
    from bot import cancel
    from handlers.subscriptions import open_sync_settings

    group_chat_id = -100123456789
    application, bot = _app(db)

    update, query = _cb_update(_FREE_UID, "x")
    query.message.chat_id = group_chat_id
    query.message.chat = SimpleNamespace(type=ChatType.SUPERGROUP)
    update.effective_chat = SimpleNamespace(id=group_chat_id, type=ChatType.SUPERGROUP)
    ctx = _ctx(application)
    state = await cancel(update, ctx)
    assert state == ConversationHandler.END
    bot.send_message.assert_awaited()
    sent_chat_id = bot.send_message.call_args.kwargs.get(
        "chat_id", bot.send_message.call_args.args[0]
    )
    assert sent_chat_id == group_chat_id

    bot.send_message.reset_mock()
    update = _msg_update(_FREE_UID, "sync")
    update.effective_chat = SimpleNamespace(id=group_chat_id, type=ChatType.SUPERGROUP)
    ctx = _ctx(application)
    with patch(
        "handlers.subscriptions.prem.has_feature", new=AsyncMock(return_value=False)
    ):
        await open_sync_settings(update, ctx)
    assert bot.send_message.await_count >= 1
    for call in bot.send_message.call_args_list:
        cid = call.kwargs.get("chat_id", call.args[0] if call.args else None)
        assert cid == group_chat_id


async def _smoke_welcome_demo_locale(db) -> None:
    from bot import _ensure_welcome_premium_channel_subscription
    import premium as prem

    uid = _FREE_UID + 42
    db.upsert_user(uid)
    application, bot = _app(db)
    twitch = application.bot_data["twitch"]
    twitch.get_user = MagicMock(
        return_value={"id": "999", "login": prem.twitch_channel_login() or "marfapr"}
    )
    twitch.get_live_streams = MagicMock(return_value={})
    with patch(
        "bot.prem.may_enable_subscription_async", new=AsyncMock(return_value=True)
    ):
        skipped = await _ensure_welcome_premium_channel_subscription(
            application, bot, uid, "en"
        )
    assert skipped is None
    assert db.get_subscriptions_by_owner(uid) == []

    with patch(
        "bot.prem.may_enable_subscription_async", new=AsyncMock(return_value=True)
    ):
        skipped_it = await _ensure_welcome_premium_channel_subscription(
            application, bot, uid, "it"
        )
    assert skipped_it is None
    assert db.get_subscriptions_by_owner(uid) == []

    seeded = await _ensure_welcome_premium_channel_subscription(
        application, bot, uid, "ru"
    )
    assert seeded is not None
    sub_id, channel, enabled = seeded
    assert channel == (prem.twitch_channel_login() or "marfapr")
    assert enabled is False
    rows = db.get_subscriptions_by_owner(uid)
    assert any(
        s.id == sub_id and not s.enabled and s.delay_minutes == 10 for s in rows
    )

    # Prefer offline: live promo channel is skipped → no seed when only candidate is live.
    uid_live = uid + 2
    db.upsert_user(uid_live)
    twitch.get_live_streams = MagicMock(return_value={"999": {"id": "s1"}})
    assert (
        await _ensure_welcome_premium_channel_subscription(
            application, bot, uid_live, "ru"
        )
        is None
    )
    assert db.get_subscriptions_by_owner(uid_live) == []
    twitch.get_live_streams = MagicMock(return_value={})

    uid_uk = uid + 1
    db.upsert_user(uid_uk)
    seeded_uk = await _ensure_welcome_premium_channel_subscription(
        application, bot, uid_uk, "uk"
    )
    assert seeded_uk is not None
    assert seeded_uk[1] == (prem.twitch_channel_login() or "marfapr")
    assert seeded_uk[2] is False


async def _smoke_welcome_demo_deferred_offer(db) -> None:
    from bot import WELCOME_DEMO_OFFER_AFTER_SEC, _send_welcome_bundle
    from handlers.subscriptions import (
        offer_due_welcome_demos,
        on_welcome_demo_offer_no,
        on_welcome_demo_offer_yes,
    )
    import premium as prem

    uid = _FREE_UID + 77
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    application, bot = _app(db)
    twitch = application.bot_data["twitch"]
    twitch.get_user = MagicMock(
        return_value={"id": "999", "login": prem.twitch_channel_login() or "marfapr"}
    )
    twitch.get_live_streams = MagicMock(return_value={})

    with patch("bot.sync_stream_chat_menu_button", new=AsyncMock()), patch(
        "bot._pulse_reply_keyboard", new=AsyncMock()
    ):
        await _send_welcome_bundle(
            application, bot, uid, uid, "ru", first_start=True
        )
    assert db.get_subscriptions_by_owner(uid) == []
    due = db.get_welcome_demo_due_at(uid)
    assert due is not None
    assert due > int(__import__("time").time()) + WELCOME_DEMO_OFFER_AFTER_SEC - 60

    # Not due yet → job no-ops.
    ctx = _ctx(application)
    ctx.bot = bot
    await offer_due_welcome_demos(ctx)
    assert bot.send_message.await_count == 1  # welcome only (pulse patched)
    assert db.get_welcome_demo_due_at(uid) == due

    db.set_welcome_demo_due_at(uid, 1)
    bot.send_message.reset_mock()
    await offer_due_welcome_demos(ctx)
    assert db.get_welcome_demo_due_at(uid) is None
    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.kwargs.get("reply_markup") is not None

    # Decline path.
    uid2 = uid + 1
    db.upsert_user(uid2)
    db.set_user_locale(uid2, "ru")
    db.set_welcome_demo_due_at(uid2, 1)
    update, _q = _cb_update(uid2, "welcome_offer:no")
    await on_welcome_demo_offer_no(update, _ctx(application))
    assert db.get_welcome_demo_due_at(uid2) is None
    assert db.get_subscriptions_by_owner(uid2) == []

    # Accept → enabled demo.
    uid3 = uid + 2
    db.upsert_user(uid3)
    db.set_user_locale(uid3, "ru")
    update, _q = _cb_update(uid3, "welcome_offer:yes")
    await on_welcome_demo_offer_yes(update, _ctx(application))
    rows = db.get_subscriptions_by_owner(uid3)
    assert len(rows) == 1 and rows[0].enabled is True
    assert rows[0].delay_minutes == 10


async def _smoke_wizard_draft_remind(db) -> None:
    from handlers.subscriptions import offer_due_wizard_draft_reminds
    from handlers.wizard import WIZARD_DRAFT_REMIND_AFTER_SEC, start_new_subscription

    uid = _FREE_UID + 91
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    application, bot = _app(db)
    ctx = _ctx(application)
    ctx.bot = bot

    # First wizard open schedules one-shot remind.
    update = _msg_update(uid, "/new")
    with patch(
        "handlers.wizard._go_alert_type_prompt",
        new=AsyncMock(return_value=1),
    ):
        await start_new_subscription(update, ctx)
    due = db.get_wizard_draft_remind_due_at(uid)
    assert due is not None
    assert due > int(__import__("time").time()) + WIZARD_DRAFT_REMIND_AFTER_SEC - 60
    assert db.schedule_wizard_draft_remind_once(uid, due + 1) is False

    # Due but no unfinished draft → claim done, no DM.
    with db._conn() as conn:
        conn.execute(
            "UPDATE users SET wizard_draft_remind_due_at = 1, "
            "wizard_draft_reminded = 0 WHERE user_id = ?",
            (uid,),
        )
    bot.send_message.reset_mock()
    await offer_due_wizard_draft_reminds(ctx)
    assert bot.send_message.await_count == 0
    assert db.get_wizard_draft_remind_due_at(uid) is None

    # Unfinished draft + day already claimed → permanently skipped, no DM.
    uid2 = uid + 1
    db.upsert_user(uid2)
    db.set_user_locale(uid2, "ru")
    assert db.schedule_wizard_draft_remind_once(uid2, 1) is True
    db.add_subscription(
        owner_id=uid2,
        twitch_username="draftchan",
        twitch_user_id="91001",
        message_template="Live {streamer}",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
        notify_on_live=True,
    )
    assert db.try_claim_engagement_nudge_day(uid2) is True
    bot.send_message.reset_mock()
    await offer_due_wizard_draft_reminds(ctx)
    assert bot.send_message.await_count == 0
    assert db.get_wizard_draft_remind_due_at(uid2) is None

    # Draft present, free day → send DM and burn the day slot.
    uid3 = uid + 2
    db.upsert_user(uid3)
    db.set_user_locale(uid3, "ru")
    assert db.schedule_wizard_draft_remind_once(uid3, 1) is True
    db.add_subscription(
        owner_id=uid3,
        twitch_username="draftchan2",
        twitch_user_id="91002",
        message_template="Live {streamer}",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
        notify_on_live=True,
    )
    bot.send_message.reset_mock()
    await offer_due_wizard_draft_reminds(ctx)
    assert bot.send_message.await_count == 1
    sent_text = str(bot.send_message.await_args.args[1])
    assert "незавершённый" in sent_text.lower()
    assert db.try_claim_engagement_nudge_day(uid3) is False


async def _smoke_pause_sub_start(db) -> None:
    from handlers.subscriptions import handle_pause_sub_start_arg, on_alert_pause
    from i18n import t

    uid = _FREE_UID + 55
    db.upsert_user(uid)
    db.set_user_locale(uid, "ru")
    sub_id = db.add_subscription(
        owner_id=uid,
        twitch_username="pauseme",
        twitch_user_id="tw_pause",
        message_template="hi",
        dest_type="dm",
        chat_id=uid,
        thread_id=None,
        enabled=True,
    )
    application, _bot = _app(db)
    update = _msg_update(uid, f"/start pause_{sub_id}")
    ctx = _ctx(application)
    ctx.args = [f"pause_{sub_id}"]
    with patch("handlers.subscriptions.analytics.capture") as capture:
        handled = await handle_pause_sub_start_arg(update, ctx)
    assert handled is True
    sub = db.get_subscription(sub_id, uid)
    assert sub is not None and sub.enabled is False
    assert capture.call_args.args[1] == "subscription_paused_from_alert"
    assert capture.call_args.args[2].get("via") == "start"
    update.effective_message.reply_text.assert_awaited()
    text = update.effective_message.reply_text.call_args.args[0]
    assert text == t("alert_pause_done", "ru", channel="pauseme")

    update.effective_message.reply_text.reset_mock()
    ctx.args = [f"pause_{sub_id}"]
    handled2 = await handle_pause_sub_start_arg(update, ctx)
    assert handled2 is True
    already = update.effective_message.reply_text.call_args.args[0]
    assert already == t("alert_pause_already", "ru", channel="pauseme")

    # Callback path (current DM alert button).
    sub_id2 = db.add_subscription(
        owner_id=uid,
        twitch_username="pausecb",
        twitch_user_id="tw_pause_cb",
        message_template="hi",
        dest_type="dm",
        chat_id=uid,
        thread_id=None,
        enabled=True,
    )
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    update2, query = _cb_update(uid, f"alert_pause:{sub_id2}")
    query.message.reply_markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("keep", url="https://twitch.tv/x"),
                InlineKeyboardButton("pause", callback_data=f"alert_pause:{sub_id2}"),
            ]
        ]
    )
    ctx2 = _ctx(application)
    with patch("handlers.subscriptions.analytics.capture") as capture2:
        await on_alert_pause(update2, ctx2)
    sub2 = db.get_subscription(sub_id2, uid)
    assert sub2 is not None and sub2.enabled is False
    assert capture2.call_args.args[1] == "subscription_paused_from_alert"
    assert capture2.call_args.args[2].get("via") == "callback"
    query.answer.assert_awaited()
    toast = query.answer.call_args.args[0]
    assert toast == t("alert_pause_done", "ru", channel="pausecb")
    query.edit_message_reply_markup.assert_awaited()
    new_markup = query.edit_message_reply_markup.await_args.kwargs.get("reply_markup")
    assert new_markup is not None
    left = [b.callback_data or b.url for row in new_markup.inline_keyboard for b in row]
    assert "https://twitch.tv/x" in left
    assert not any(
        (isinstance(v, str) and v.startswith("alert_pause:")) for v in left
    )


async def _smoke_defedit_handoff_frozen_callback(db) -> None:
    """Defaults editor handoff must not mutate frozen CallbackQuery.data (PTB 21+)."""
    from telegram import CallbackQuery, User, Update

    from handlers.stream_defaults import _handoff_edit_field

    application, _bot = _app(db)
    ctx = _ctx(application)
    user = User(id=_FREE_UID, first_name="t", is_bot=False)
    query = CallbackQuery(
        id="1",
        from_user=user,
        chat_instance="x",
        data="defedit:0:template",
    )
    update = MagicMock(spec=Update)
    update.callback_query = query

    starter = AsyncMock(return_value=ConversationHandler.END)
    with patch(
        "handlers.subscriptions.start_edit_template", starter
    ):
        state = await _handoff_edit_field(update, ctx, "template")

    assert state == ConversationHandler.END
    assert query.data == "defedit:0:template"
    assert ctx.user_data.get("editing_defaults") is True
    assert ctx.user_data.get("edit_sub_id") == 0
    starter.assert_awaited_once_with(update, ctx)


async def _smoke_defedit_receive_template(db) -> None:
    """Defaults editor: sending a template with edit_sub_id=0 must save draft + notify."""
    from bot import receive_edit_template
    from stream_alert_defaults import ensure_defaults_draft

    application, bot = _app(db)
    db.upsert_user(_FREE_UID)
    ctx = _ctx(
        application,
        user_data={
            "editing_defaults": True,
            "edit_sub_id": 0,
            "wizard_edit": True,
        },
    )
    ensure_defaults_draft(ctx.user_data, db, _FREE_UID)
    update = _msg_update(_FREE_UID, text="Live: {username} — {game}")
    update.effective_message.link_preview_options = None

    with patch(
        "bot._offer_template_typo_fix", new=AsyncMock(return_value=False)
    ), patch(
        "handlers.stream_defaults.show_defaults_editor",
        new=AsyncMock(),
    ):
        state = await receive_edit_template(update, ctx)

    assert state == ConversationHandler.END
    draft = ctx.user_data.get("stream_defaults_draft") or {}
    assert draft.get("message_template") == "Live: {username} — {game}"
    # Must notify (not silent END on edit_sub_id=0).
    assert bot.send_message.await_count >= 1
    sent = " ".join(str(c.args[1]) for c in bot.send_message.await_args_list if c.args)
    assert "черновик" in sent.lower() or "draft" in sent.lower()


async def _smoke_broadcast_metrics(db) -> None:
    """A broadcast records sent and failed recipients as counter points."""
    from datetime import datetime, timezone

    import metrics as metrics_mod
    from handlers.broadcast import _send_admin_broadcast

    class _Recorder:
        def __init__(self) -> None:
            self.points: list[tuple[object, dict]] = []

        def add(self, value, attributes=None) -> None:
            self.points.append((value, dict(attributes or {})))

    counter = _Recorder()
    saved = (metrics_mod._enabled, metrics_mod._broadcast_counter)
    metrics_mod._enabled = True
    metrics_mod._broadcast_counter = counter
    sent = failed = total = None
    try:
        application, _bot = _app(db)
        ctx = _ctx(application)
        broadcast_id = db.add_scheduled_broadcast(
            "bot_update", "hi", datetime.now(timezone.utc).isoformat(), _ADMIN_UID
        )
        recipients = [_FREE_UID + 60, _FREE_UID + 61]
        for uid in recipients:
            db.upsert_user(uid)
            db.set_user_locale(uid, "ru")
        with patch(
            "handlers.broadcast.build_translations", return_value={"ru": "hi"}
        ):
            with patch(
                "handlers.broadcast._send_dm_html",
                new=AsyncMock(side_effect=[("sent", 11), "failed"]),
            ):
                sent, failed, total = await _send_admin_broadcast(
                    ctx,
                    "bot_update",
                    "hi",
                    broadcast_id=broadcast_id,
                    recipient_ids=recipients,
                )
    finally:
        metrics_mod._enabled, metrics_mod._broadcast_counter = saved
    assert (sent, failed, total) == (1, 1, 2)
    assert counter.points == [
        (1, {"msg_type": "bot_update", "outcome": "sent"}),
        (1, {"msg_type": "bot_update", "outcome": "failed"}),
    ]


async def _run_smoke() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = open_database(Path(td) / "smoke.db")
        db.upsert_user(_FREE_UID)
        db.upsert_user(_ADMIN_UID)
        db.set_user_locale(_FREE_UID, "ru")
        db.set_user_locale(_ADMIN_UID, "ru")

        await _smoke_schedule(db)
        await _smoke_settings_oauth(db)
        await _smoke_watch(db)
        await _smoke_wizard(db)
        await _smoke_group_chat_replies(db)
        await _smoke_subscriptions(db)
        await _smoke_subs_list_format_batch(db)
        await _smoke_premium_and_menus(db)
        await _smoke_broadcast_metrics(db)
        await _smoke_delivery_and_helpers(db)
        await _smoke_pause_sub_start(db)
        await _smoke_welcome_demo_locale(db)
        await _smoke_welcome_demo_deferred_offer(db)
        await _smoke_wizard_draft_remind(db)
        await _smoke_defedit_handoff_frozen_callback(db)
        await _smoke_defedit_receive_template(db)


def check_handler_smoke() -> None:
    asyncio.run(_run_smoke())
