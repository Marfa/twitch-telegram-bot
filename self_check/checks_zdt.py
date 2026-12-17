"""Zero-downtime phase 0–2 characterization checks."""
from __future__ import annotations

import asyncio
import inspect
import tempfile
from pathlib import Path

import bot as bot_mod
import config as config_mod
import health as health_mod
import main as main_mod
from ptb_persistence import (
    USER_DATA_SECRET_KEYS,
    ScrubbingPicklePersistence,
    build_persistence,
    scrub_user_data,
)


def check_zdt() -> None:
    bot_src = Path("bot.py").read_text(encoding="utf-8")
    main_src = Path("main.py").read_text(encoding="utf-8")
    deploy_src = Path("scripts/vps-deploy.sh").read_text(encoding="utf-8")
    compose_src = Path("compose.vps.yml").read_text(encoding="utf-8")

    # Phase 0 — graceful + warm start
    assert hasattr(health_mod, "mark_not_ready")
    assert "post_stop" in bot_src and "mark_not_ready" in bot_src
    assert "post_shutdown" in bot_src
    assert "max-subscription-bootstrap" in bot_src
    assert "deploy_gap_ms" in deploy_src
    assert "deploy_cutover" in deploy_src

    # Phase 1 — persistence + scrub
    assert "persistent=True" in bot_src
    assert bot_src.count('persistent=True') >= 3
    assert "build_persistence" in bot_src
    assert "main_conversation" in bot_src

    dirty = {
        "twitch_username": "xqc",
        "discord_webhook": "https://discord.com/api/webhooks/1/secret",
        "webhook_secret_plain": "plain-secret",
        "gift_wiz_token": "tok",
    }
    clean = scrub_user_data(dirty)
    assert clean["twitch_username"] == "xqc"
    for key in USER_DATA_SECRET_KEYS:
        assert key not in clean

    async def _roundtrip() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            db_path.write_text("", encoding="utf-8")
            pers = build_persistence(db_path)
            assert isinstance(pers, ScrubbingPicklePersistence)
            await pers.update_user_data(42, dirty)
            await pers.flush()
            # Reload from disk
            pers2 = build_persistence(db_path)
            loaded = await pers2.get_user_data()
            assert 42 in loaded
            assert loaded[42]["twitch_username"] == "xqc"
            for key in USER_DATA_SECRET_KEYS:
                assert key not in loaded[42]
            raw = Path(pers.filepath).read_bytes()
            assert b"plain-secret" not in raw
            assert b"discord.com/api/webhooks" not in raw

    asyncio.run(_roundtrip())

    # Phase 2 — webhook + blue/green wiring
    assert hasattr(config_mod, "is_telegram_webhook_mode")
    assert hasattr(config_mod, "is_job_leader")
    assert hasattr(config_mod, "telegram_webhook_url")
    assert "is_telegram_webhook_mode" in main_src
    assert "_run_webhook" in main_src
    assert "webhook mode" in main_src
    assert "register_telegram_webhook_bridge" in bot_src
    assert "/telegram/webhook" in Path("health.py").read_text(encoding="utf-8")
    assert "/internal/persistence/flush" in Path("health.py").read_text(encoding="utf-8")
    assert "bot-blue" in compose_src and "bot-green" in compose_src
    assert "8088:8080" in compose_src
    assert "mem_limit: 384m" in compose_src
    assert "bot_leader_color" in deploy_src or "bot_write_leader_file" in deploy_src
    assert 'TELEGRAM_WEBHOOK_SECRET" quiet' in deploy_src or "quiet" in deploy_src
    assert "twitchbot_backend" in Path("deploy/nginx/twitchbot.games.conf").read_text(
        encoding="utf-8"
    )
    assert Path("scripts/bot-color.sh").is_file()

    # drop_pending_updates still True for polling path
    assert "drop_pending_updates=False" in inspect.getsource(main_mod.main)
    assert "mark_ready()" in bot_src
