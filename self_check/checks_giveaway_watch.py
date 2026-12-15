"""Giveaway-watch prefs + platform matching self-check."""

from __future__ import annotations

from types import SimpleNamespace

import premium as prem
from db.models import (
    GiveawayPlatformPref,
    GiveawayWatchPrefs,
    alert_type_from_payload,
    dump_giveaway_watch_prefs,
    is_giveaway_watch_sub,
    parse_giveaway_watch_prefs,
)
from giveaway_sources import GiveawayOffer
from handlers.giveaway_watch import (
    _game_pick_keyboard,
    canonicalize_igdb_platform_name,
    cut_matches_offer,
    edit_giveaway_watch_options_keyboard,
    offer_matches_game,
    platforms_match_offer,
)


def _check_prefs_roundtrip() -> None:
    prefs = GiveawayWatchPrefs(
        igdb_game_id=42,
        game_name="Demo Game",
        platforms=[
            GiveawayPlatformPref(platform_id=6, platform_name="PC (Microsoft Windows)"),
            GiveawayPlatformPref(platform_id=48, platform_name="PlayStation 4"),
        ],
        notified_keys=["gamerpower:1"],
        deal_cut_min=25,
        from_steam_sync=True,
        steam_app_id=570,
    )
    raw = dump_giveaway_watch_prefs(prefs)
    back = parse_giveaway_watch_prefs(raw)
    assert back is not None
    assert back.igdb_game_id == 42
    assert back.game_name == "Demo Game"
    assert len(back.platforms) == 2
    assert back.notified_keys == ["gamerpower:1"]
    assert back.deal_cut_min == 25
    assert back.from_steam_sync is True
    assert back.steam_app_id == 570
    assert alert_type_from_payload({"giveaway_watch_prefs": raw}) == "giveaway_watch"
    assert is_giveaway_watch_sub(SimpleNamespace(giveaway_watch_prefs=raw))
    assert prem.is_live_only_alert(SimpleNamespace(giveaway_watch_prefs=raw))
    # Legacy JSON without deal_cut_min → free-only.
    legacy = parse_giveaway_watch_prefs(
        '{"igdb_game_id":1,"game_name":"X","platforms":[],"notified_keys":[]}'
    )
    assert legacy is not None and legacy.deal_cut_min is None
    assert legacy.from_steam_sync is False
    assert legacy.steam_app_id is None


def _check_empty_platforms_any() -> None:
    prefs = GiveawayWatchPrefs(igdb_game_id=1, game_name="X", platforms=[])
    raw = dump_giveaway_watch_prefs(prefs)
    back = parse_giveaway_watch_prefs(raw)
    assert back is not None
    assert back.platforms == []
    offer = GiveawayOffer(
        source="gamerpower",
        external_id="9",
        title="X",
        store_id="steam",
        platform_ids=("pc",),
        claim_url="https://example.com",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="steam|x",
    )
    assert platforms_match_offer(back, offer)


def _check_platform_canonicalize() -> None:
    assert "pc" in canonicalize_igdb_platform_name("PC (Microsoft Windows)")
    assert "ps5" in canonicalize_igdb_platform_name("PlayStation 5")
    prefs = GiveawayWatchPrefs(
        igdb_game_id=1,
        game_name="X",
        platforms=[
            GiveawayPlatformPref(platform_id=6, platform_name="PC (Microsoft Windows)")
        ],
    )
    pc = GiveawayOffer(
        source="itad",
        external_id="1",
        title="X",
        store_id="steam",
        platform_ids=("pc",),
        claim_url="",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="steam|x",
    )
    switch = GiveawayOffer(
        source="itad",
        external_id="2",
        title="X",
        store_id="nintendo_eshop",
        platform_ids=("switch",),
        claim_url="",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="nintendo|x",
    )
    assert platforms_match_offer(prefs, pc)
    assert not platforms_match_offer(prefs, switch)


def _check_game_pick_keyboard_company_label() -> None:
    # Regression: labels are dict[int, str], not (pub, dev) tuples.
    # Unpacking a multi-char string as 2-tuple raises ValueError.
    markup = _game_pick_keyboard(
        [{"id": 1, "name": "Half-Life"}],
        "en",
        companies={1: "Valve"},
    )
    label = markup.inline_keyboard[0][0].text
    assert "Half-Life" in label
    assert "Valve" in label


def _check_cut_matches_offer() -> None:
    free = GiveawayOffer(
        source="gamerpower",
        external_id="1",
        title="X",
        store_id="steam",
        platform_ids=("pc",),
        claim_url="",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="steam|x",
        cut=None,
    )
    deal15 = GiveawayOffer(
        source="itad_deal",
        external_id="2",
        title="X",
        store_id="steam",
        platform_ids=("pc",),
        claim_url="",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="steam|x2",
        cut=15,
    )
    deal50 = GiveawayOffer(
        source="itad_deal",
        external_id="3",
        title="X",
        store_id="steam",
        platform_ids=("pc",),
        claim_url="",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="steam|x3",
        cut=50,
    )
    free_only = GiveawayWatchPrefs(igdb_game_id=1, game_name="X", deal_cut_min=None)
    from15 = GiveawayWatchPrefs(igdb_game_id=1, game_name="X", deal_cut_min=15)
    from40 = GiveawayWatchPrefs(igdb_game_id=1, game_name="X", deal_cut_min=40)
    assert cut_matches_offer(free_only, free)
    assert not cut_matches_offer(free_only, deal15)
    assert cut_matches_offer(from15, free)
    assert cut_matches_offer(from15, deal15)
    assert cut_matches_offer(from15, deal50)
    assert cut_matches_offer(from40, free)
    assert not cut_matches_offer(from40, deal15)
    assert cut_matches_offer(from40, deal50)
    kb = edit_giveaway_watch_options_keyboard(9, "en")
    texts = [b.text for row in kb.inline_keyboard for b in row]
    assert any("discount" in (b.callback_data or "") for row in kb.inline_keyboard for b in row)
    assert len(texts) >= 2


def _check_offer_matches_game_string_only() -> None:
    # Hot path must not hit igdb_search (was ~60s/catalog on the asyncio loop).
    import inspect

    src = inspect.getsource(offer_matches_game)
    assert "igdb_search_games_by_name" not in src
    offer = GiveawayOffer(
        source="gamerpower",
        external_id="1",
        title="Grab Demo Game on Steam — Free!",
        store_id="steam",
        platform_ids=("pc",),
        claim_url="https://example.com",
        start_at="",
        end_at="",
        description="",
        image_url="",
        dedupe_key="steam|demo",
    )
    assert offer_matches_game(None, offer, igdb_game_id=42, game_name="Demo Game")
    assert not offer_matches_game(
        None, offer, igdb_game_id=42, game_name="Other Title"
    )
    assert not offer_matches_game(None, offer, igdb_game_id=42, game_name="")


def _check_igdb_platforms_for_game() -> None:
    import tempfile
    from pathlib import Path

    from db import open_database

    with tempfile.TemporaryDirectory() as tmp:
        db = open_database(Path(tmp) / "bot.db")
        assert db.igdb_platforms_for_game(0) == []
        with db._conn() as conn:
            conn.execute(
                "INSERT INTO igdb_platforms (id, name) VALUES (?, ?), (?, ?)",
                (6, "PC (Microsoft Windows)", 48, "PlayStation 4"),
            )
            conn.execute(
                """
                INSERT INTO igdb_release_dates (id, game_id, platform_id, date, human)
                VALUES (1, 99, 48, 1, ''), (2, 99, 6, 1, ''), (3, 99, 6, 2, '')
                """
            )
            conn.commit()
        rows = db.igdb_platforms_for_game(99)
        assert [r["platform_id"] for r in rows] == [6, 48]
        assert rows[0]["platform_name"].startswith("PC")


def run() -> None:
    _check_prefs_roundtrip()
    _check_empty_platforms_any()
    _check_platform_canonicalize()
    _check_game_pick_keyboard_company_label()
    _check_cut_matches_offer()
    _check_offer_matches_game_string_only()
    _check_igdb_platforms_for_game()


if __name__ == "__main__":
    run()
    print("ok")
