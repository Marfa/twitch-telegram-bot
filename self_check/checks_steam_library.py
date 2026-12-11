"""Steam library import helpers (GaugeDB parse + routing gates)."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from db.sqlite import SqliteDatabase
from gaugedb import normalize_steam_id64, parse_steam_profile_input
from handlers.giveaways import giveaways_hub_keyboard
from handlers.steam_library import _steam_pc_platform_prefs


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


def _check_hub_has_steam_button() -> None:
    markup = giveaways_hub_keyboard("ru", digest_enabled=False, show_fresh=False)
    flat = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "gv:steam" in flat
    assert "gv:watch" in flat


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
            sync_giveaways=True,
            sync_releases=False,
        )
        row = db.get_steam_sync(1)
        assert row is not None
        assert row.steam_id == "76561197960287930"
        assert row.period_days == 7
        assert row.sync_giveaways is True
        assert row.sync_releases is False
        db.upsert_steam_sync(
            1,
            "76561197960287930",
            period_days=7,
            next_sync_at="2026-01-08T00:00:00+00:00",
            sync_releases=True,
        )
        row2 = db.get_steam_sync(1)
        assert row2 is not None
        assert row2.sync_giveaways is True
        assert row2.sync_releases is True
        assert db.has_any_periodic_steam_sync()
        assert db.delete_steam_sync(1)
        assert db.get_steam_sync(1) is None


def _check_steam_pc_prefs_empty_without_platforms() -> None:
    with TemporaryDirectory() as tmp:
        db = SqliteDatabase(Path(tmp) / "t.db")
        assert _steam_pc_platform_prefs(db, 999999999) == []


def run() -> None:
    _check_parse_steam_input()
    _check_hub_has_steam_button()
    _check_steam_sync_roundtrip()
    _check_steam_pc_prefs_empty_without_platforms()
