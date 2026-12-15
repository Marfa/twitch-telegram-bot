"""Steam library import helpers (GaugeDB parse + PC/Steam release matching)."""

from __future__ import annotations

import inspect
from pathlib import Path
from tempfile import TemporaryDirectory

from db.sqlite import SqliteDatabase
from gaugedb import iter_player_wishlist, normalize_steam_id64, parse_steam_profile_input
from handlers.giveaways import giveaways_hub_keyboard
from handlers.steam_library import (
    _game_already_released,
    _merge_candidates,
    _steam_future_pc_platforms,
)
from i18n import t


def _check_parse_steam_input() -> None:
    assert normalize_steam_id64("76561197960287930") == "76561197960287930"
    assert normalize_steam_id64("123") is None
    assert parse_steam_profile_input("76561197960287930") == (
        "steamid",
        "76561197960287930",
    )
    assert parse_steam_profile_input(
        "https://steamcommunity.com/profiles/76561197960287930/"
    ) == ("steamid", "76561197960287930")
    assert parse_steam_profile_input(
        "https://steamcommunity.com/id/gabelogannewell"
    ) == ("vanity", "gabelogannewell")
    assert parse_steam_profile_input("not a steam id!!!") is None


def _check_hub_has_steam_on_giveaways() -> None:
    markup = giveaways_hub_keyboard("ru", digest_enabled=False, show_fresh=False)
    flat = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "gv:steam" in flat
    assert "gv:watch" in flat


def _check_wishlist_parse() -> None:
    from unittest.mock import patch

    ready = {
        "status": "ready",
        "games": [
            {"appId": 620, "name": "Portal 2", "priority": 1},
            {"appId": None, "name": "broken", "priority": 0},
        ],
    }
    # CI has no GAUGEDB_API_KEY (the tracked .env is encrypted), so the key gate
    # must be patched too; this check is about wishlist parsing, not auth.
    with (
        patch("gaugedb.api_configured", return_value=True),
        patch("gaugedb.get_player_wishlist", return_value=ready),
    ):
        status, games = iter_player_wishlist("76561197960287930")
    assert status == "ready"
    assert [g["appId"] for g in games] == [620]
    # Priority 1 highest; 0 unranked last — even if API returns shuffled.
    shuffled = {
        "status": "ready",
        "games": [
            {"appId": 10, "name": "Unranked", "priority": 0},
            {"appId": 30, "name": "Third", "priority": 3},
            {"appId": 20, "name": "First", "priority": 1},
            {"appId": 25, "name": "Second", "priority": 2},
        ],
    }
    with (
        patch("gaugedb.api_configured", return_value=True),
        patch("gaugedb.get_player_wishlist", return_value=shuffled),
    ):
        _, ordered = iter_player_wishlist("76561197960287930")
    assert [g["appId"] for g in ordered] == [20, 25, 30, 10]
    with (
        patch("gaugedb.api_configured", return_value=True),
        patch(
            "gaugedb.get_player_wishlist",
            return_value={"status": "private", "games": None},
        ),
    ):
        assert iter_player_wishlist("76561197960287930") == ("private", [])
    with (
        patch("gaugedb.api_configured", return_value=False),
        patch("gaugedb.get_player_wishlist", return_value=ready) as fetch,
    ):
        assert iter_player_wishlist("76561197960287930") == ("unavailable", [])
        fetch.assert_not_called()


def _check_prune_steam_watches_only_when_ready() -> None:
    from db.models import (
        GiveawayWatchPrefs,
        dump_giveaway_watch_prefs,
    )
    from handlers.steam_library import _prune_steam_origin_watches

    with TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "t.db")
        steam = GiveawayWatchPrefs(
            igdb_game_id=1,
            game_name="Keep Me",
            from_steam_sync=True,
            steam_app_id=100,
        )
        gone = GiveawayWatchPrefs(
            igdb_game_id=2,
            game_name="Remove Me",
            from_steam_sync=True,
            steam_app_id=200,
        )
        manual = GiveawayWatchPrefs(
            igdb_game_id=3,
            game_name="Manual",
            from_steam_sync=False,
            steam_app_id=200,
        )
        for prefs in (steam, gone, manual):
            db.add_subscription(
                owner_id=1,
                twitch_username=prefs.game_name.lower().replace(" ", ""),
                twitch_user_id=f"gvw:1:{prefs.igdb_game_id}",
                message_template="x",
                dest_type="dm",
                chat_id=1,
                thread_id=None,
                disable_link_preview=True,
                enabled=False,
                giveaway_watch_prefs=dump_giveaway_watch_prefs(prefs),
            )
        removed = _prune_steam_origin_watches(
            db, 1, kind="giveaway", keep_app_ids={100}, to_cart=False
        )
        assert removed == ["Remove Me"]
        left = db.get_subscriptions_by_owner(1)
        assert {s.twitch_username for s in left} == {"keepme", "manual"}


def _check_discounts_need_released_pc_game() -> None:
    now = 1_700_000_000  # 2023-11-14
    console_only = [
        {
            "date": now + 86400 * 90,
            "platform_id": 167,
            "platform_name": "PlayStation 5",
        }
    ]
    released_pc = [
        {
            "date": now - 86400 * 90,
            "platform_id": 6,
            "platform_name": "PC (Microsoft Windows)",
        }
    ]
    future_pc = [
        {
            "date": now + 86400 * 90,
            "platform_id": 6,
            "platform_name": "PC (Microsoft Windows)",
        }
    ]
    game = {"id": 1, "name": "x", "first_release_date": None}
    assert not _game_already_released(game, console_only, now=now)
    assert not _game_already_released(game, future_pc, now=now)
    assert _game_already_released(game, released_pc, now=now)
    assert _game_already_released(
        {"id": 2, "first_release_date": now - 10}, [], now=now
    )
    assert not _game_already_released(
        {"id": 3, "first_release_date": now + 10}, [], now=now
    )


def _check_merge_keeps_one_watch_per_game() -> None:
    pc = _steam_future_pc_platforms(
        [
            {
                "date": 4_000_000_000,
                "platform_id": 6,
                "platform_name": "PC (Microsoft Windows)",
                "human": "soon",
            }
        ],
        now=1_700_000_000,
    )
    merged = _merge_candidates(
        [
            {"igdb_game_id": 7, "game_name": "A", "platforms": []},
            {"igdb_game_id": 7, "game_name": "A", "platforms": pc},
            {"igdb_game_id": 8, "game_name": "B", "platforms": pc},
        ]
    )
    assert [m["igdb_game_id"] for m in merged] == [7, 8]
    assert len(merged[0]["platforms"]) == 1


def _check_steam_sync_roundtrip() -> None:
    with TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "t.db")
        assert db.get_steam_sync(1) is None
        db.upsert_steam_sync(
            1,
            "76561197960287930",
            period_days=7,
            next_sync_at="2026-01-01T00:00:00+00:00",
            last_sync_at="2026-01-01T00:00:00+00:00",
            sync_giveaways=False,
            sync_releases=True,
        )
        row = db.get_steam_sync(1)
        assert row is not None
        assert row.steam_id == "76561197960287930"
        assert row.period_days == 7
        assert row.sync_giveaways is False
        assert row.sync_releases is True
        db.upsert_steam_sync(
            1,
            "76561197960287930",
            period_days=7,
            next_sync_at="2026-01-08T00:00:00+00:00",
            sync_releases=False,
        )
        row2 = db.get_steam_sync(1)
        assert row2 is not None
        assert row2.sync_releases is False
        assert not db.has_any_periodic_steam_sync()
        db.upsert_steam_sync(
            1,
            "76561197960287930",
            period_days=7,
            next_sync_at="2026-01-08T00:00:00+00:00",
            sync_releases=True,
        )
        assert db.has_any_periodic_steam_sync()
        assert db.delete_steam_sync(1)
        assert db.get_steam_sync(1) is None


def _check_future_pc_ignores_console_ports() -> None:
    """Dome Keeper / Inzoi class: console-only future dates must not match."""
    now = 1_700_000_000  # 2023-11-14
    dates = [
        {
            "date": 1_797_206_400,  # 2026-12-14
            "platform_id": 130,
            "platform_name": "Nintendo Switch",
            "human": "Dec 14, 2026",
        },
        {
            "date": 1_806_451_200,  # Q1 2027-ish
            "platform_id": 167,
            "platform_name": "PlayStation 5",
            "human": "Q1 2027",
        },
        {
            "date": 1_664_236_800,  # 2022-09-27 already out
            "platform_id": 6,
            "platform_name": "PC (Microsoft Windows)",
            "human": "Sep 27, 2022",
        },
    ]
    assert _steam_future_pc_platforms(dates, now=now) == []
    future_pc = [
        {
            "date": now + 86400 * 30,
            "platform_id": 6,
            "platform_name": "PC (Microsoft Windows)",
            "human": "soon",
        }
    ]
    plats = _steam_future_pc_platforms(future_pc, now=now)
    assert len(plats) == 1
    assert plats[0].platform_id == 6


def _check_steam_sync_days_copy() -> None:
    from handlers.steam_library import on_steam_import_mode, receive_steam_sync_days

    ru = t("steam_import_sync_days_prompt", "ru")
    en = t("steam_import_sync_days_prompt", "en")
    assert "Steam" in ru and "фоллов" not in ru.lower()
    assert "Steam" in en and "follow" not in en.lower()
    mode_src = inspect.getsource(on_steam_import_mode)
    days_src = inspect.getsource(receive_steam_sync_days)
    assert 't("steam_import_sync_days_prompt"' in mode_src
    assert 't("import_sync_days_prompt"' not in mode_src
    assert 't("steam_import_sync_days_invalid"' in days_src


def run() -> None:
    _check_parse_steam_input()
    _check_hub_has_steam_on_giveaways()
    _check_wishlist_parse()
    _check_prune_steam_watches_only_when_ready()
    _check_discounts_need_released_pc_game()
    _check_merge_keeps_one_watch_per_game()
    _check_steam_sync_roundtrip()
    _check_future_pc_ignores_console_ports()
    _check_steam_sync_days_copy()
