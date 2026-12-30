"""Zero-downtime phase 0–2 characterization checks."""
from __future__ import annotations

import asyncio
import inspect
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
    assert "mem_limit: 768m" in compose_src
    assert "bot_leader_color" in deploy_src or "bot_write_leader_file" in deploy_src
    assert 'TELEGRAM_WEBHOOK_SECRET" quiet' in deploy_src or "quiet" in deploy_src
    assert "twitchbot_backend" in Path("deploy/nginx/twitchbot.games.conf").read_text(
        encoding="utf-8"
    )
    assert Path("scripts/bot-color.sh").is_file()

    # drop_pending_updates still True for polling path
    assert "drop_pending_updates=False" in inspect.getsource(main_mod.main)
    assert "mark_ready()" in bot_src
    assert "is_job_leader()" in bot_src
    assert "_register_menus_when_leader" in bot_src

    # Phase 3 — expand/contract migrations + rollback by upstream flip.
    assert Path("scripts/expand-contract.py").is_file()
    assert Path("scripts/run-contract-migrations.sh").is_file()
    assert Path("scripts/rollback-deploy.sh").is_file()
    rollback_src = Path("scripts/rollback-deploy.sh").read_text(encoding="utf-8")
    assert 'bot_write_nginx_upstream "$ROLLBACK_COLOR"' in rollback_src
    assert "previous" in rollback_src
    contract_src = Path("scripts/run-contract-migrations.sh").read_text(encoding="utf-8")
    assert "--phase contract" in contract_src
    assert "BOT_MAINTENANCE_WINDOW" in contract_src
    # expand before the flip, contract through the maintenance window
    assert "--phase expand" in deploy_src
    assert deploy_src.index("--phase expand") < deploy_src.index(
        'bot_write_nginx_upstream "$IDLE_COLOR"'
    )
    assert "run-contract-migrations.sh" in deploy_src
    assert "bot-maintenance.sh -- bash scripts/run-contract-migrations.sh" in deploy_src

    _check_migration_guard_and_rollback()
    _check_schema_init_skips_noop_ddl()

    # Public traffic moves first. Old jobs stop before the new color leads.
    nginx_flip = deploy_src.index('bot_write_nginx_upstream "$IDLE_COLOR"')
    old_stop = deploy_src.index(
        'docker compose -f "$COMPOSE_FILE" stop "$ACTIVE_SVC"'
    )
    leader_flip = deploy_src.index('bot_write_leader_file "$IDLE_COLOR" "$IDLE_SVC"')
    assert nginx_flip < old_stop < leader_flip

    asyncio.run(_check_restored_job_leaders())


def _check_schema_init_skips_noop_ddl() -> None:
    """Startup schema must not take AccessExclusiveLock for already-applied DDL."""
    from db.postgres import (
        PostgresDatabase,
        _is_pg_deadlock,
        schema_ddl_catalog_probe,
    )

    pg_src = Path("db/postgres.py").read_text(encoding="utf-8")
    migrate_src = Path("scripts/migrate-import-template.py").read_text(encoding="utf-8")
    deploy_src = Path("scripts/vps-deploy.sh").read_text(encoding="utf-8")
    assert "schema_ddl_catalog_probe" in pg_src
    assert "_SchemaCursor" in pg_src
    assert "_init_schema_once" in inspect.getsource(PostgresDatabase._init_schema)
    assert "open_database" in migrate_src
    assert "migrate-import-template.py" in deploy_src

    assert schema_ddl_catalog_probe(
        """
        ALTER TABLE drops_auth
        ADD COLUMN IF NOT EXISTS digest_enabled BOOLEAN NOT NULL DEFAULT FALSE
        """
    ) == ("column_exists", ("drops_auth", "digest_enabled"))
    assert schema_ddl_catalog_probe(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS topics_enabled BOOLEAN NOT NULL DEFAULT TRUE"
    ) == ("column_exists", ("users", "topics_enabled"))
    assert schema_ddl_catalog_probe(
        "ALTER TABLE igdb_games ADD COLUMN summary TEXT NOT NULL DEFAULT ''"
    ) == ("column_exists", ("igdb_games", "summary"))
    assert schema_ddl_catalog_probe(
        "CREATE TABLE IF NOT EXISTS subscriptions (id SERIAL PRIMARY KEY)"
    ) == ("table_exists", ("subscriptions",))
    assert schema_ddl_catalog_probe(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_subs_owner_id ON subscriptions(owner_id)"
    ) == ("index_exists", ("idx_subs_owner_id",))
    assert schema_ddl_catalog_probe(
        "ALTER TABLE users ALTER COLUMN topics_enabled SET DEFAULT TRUE"
    ) == ("column_default", ("users", "topics_enabled", "TRUE"))
    assert schema_ddl_catalog_probe("DROP TABLE IF EXISTS lucky_templates") == (
        "table_missing",
        ("lucky_templates",),
    )
    assert schema_ddl_catalog_probe("DROP INDEX IF EXISTS idx_alert_share_tokens_sub") == (
        "index_missing",
        ("idx_alert_share_tokens_sub",),
    )
    assert schema_ddl_catalog_probe("SELECT 1 FROM subscriptions") is None
    assert schema_ddl_catalog_probe(
        "UPDATE subscriptions SET notify_delete_fail = TRUE"
    ) is None

    class _Deadlock(Exception):
        sqlstate = "40P01"

    assert _is_pg_deadlock(_Deadlock("deadlock detected"))
    assert _is_pg_deadlock(Exception("ERROR: deadlock detected"))
    assert not _is_pg_deadlock(Exception("lock timeout"))


def _check_migration_guard_and_rollback() -> None:
    """The guard rejects destructive @expand SQL and the deploy hook stays ordered."""
    import os
    import subprocess
    import sys

    script = Path("scripts/expand-contract.py")
    with tempfile.TemporaryDirectory() as tmp:
        mig = Path(tmp)
        (mig / "0001_add_foo.sql").write_text(
            "-- @expand\nALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS foo TEXT NOT NULL DEFAULT '';\n",
            encoding="utf-8",
        )
        env = dict(os.environ, MIGRATIONS_DIR=str(mig))
        ok = subprocess.run(
            [sys.executable, str(script), "--guard"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert ok.returncode == 0, ok.stderr

        (mig / "0002_drop_foo.sql").write_text(
            "-- @expand\nALTER TABLE subscriptions DROP COLUMN IF EXISTS foo;\n",
            encoding="utf-8",
        )
        bad = subprocess.run(
            [sys.executable, str(script), "--guard"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert bad.returncode == 1 and "@expand" in bad.stderr

        # The same SQL is allowed under @contract.
        (mig / "0002_drop_foo.sql").write_text(
            "-- @contract\nALTER TABLE subscriptions DROP COLUMN IF EXISTS foo;\n",
            encoding="utf-8",
        )
        good = subprocess.run(
            [sys.executable, str(script), "--guard"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert good.returncode == 0, good.stderr

    # Contract without a maintenance window must refuse before it touches the DB.
    env = dict(os.environ, MIGRATIONS_DIR=tempfile.gettempdir())
    env.pop("BOT_MAINTENANCE_WINDOW", None)
    refused = subprocess.run(
        [sys.executable, str(script), "--phase", "contract"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 1
    assert "bot-maintenance" in refused.stderr


async def _check_restored_job_leaders() -> None:
    from db.sqlite import SqliteDatabase
    from handlers import ai_clips as ai_clips_mod
    from handlers import notifications as notifications_mod
    from handlers.broadcast import _broadcast_run_once
    from handlers.notifications import restore_pending_alert_jobs
    from handlers.stream_schedule import schedule_deferred_schedule_job

    class _FakeJobQueue:
        def __init__(self) -> None:
            self.jobs: dict[str, list[object]] = {}
            self.calls: list[dict] = []

        def get_jobs_by_name(self, name: str):
            return tuple(self.jobs.get(name, ()))

        def run_once(self, callback, when, data=None, name=None, job_kwargs=None):
            self.calls.append(
                {
                    "callback": callback,
                    "when": when,
                    "data": data,
                    "name": name,
                    "job_kwargs": job_kwargs,
                }
            )
            self.jobs.setdefault(name, []).append(object())

    def _app(db, color: str, job_queue):
        return SimpleNamespace(
            bot_data={"db": db, "color": color},
            job_queue=job_queue,
        )

    def _context(app, job_data):
        return SimpleNamespace(
            application=app,
            job=SimpleNamespace(data=job_data),
        )

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "pending_alerts.db"
        blue_db = SqliteDatabase(path)
        green_db = SqliteDatabase(path)
        blue_db.upsert_pending_alert_job(
            "delay_42",
            kind=notifications_mod.ALERT_JOB_LIVE,
            sub_id=42,
            due_at="2020-01-01T00:00:00+00:00",
            payload={"sub_id": 42, "stream_id": "s1"},
        )
        blue_jq = _FakeJobQueue()
        green_jq = _FakeJobQueue()
        blue_app = _app(blue_db, "blue", blue_jq)
        green_app = _app(green_db, "green", green_jq)
        sends: list[str] = []

        async def _send(context) -> None:
            sends.append(context.application.bot_data["color"])

        with patch(
            "handlers.notifications._send_delayed_notification", new=_send
        ):
            assert restore_pending_alert_jobs(blue_app) == 1
            assert restore_pending_alert_jobs(green_app) == 1
        assert len(blue_jq.calls) == len(green_jq.calls) == 1
        green_call = green_jq.calls[0]
        with patch("config.is_job_leader", return_value=False):
            await green_call["callback"](_context(green_app, green_call["data"]))
        assert sends == []
        assert green_db.has_pending_alert_job("delay_42")

        assert green_jq.calls[-1]["when"] == 1.0
        green_retry = green_jq.calls[-1]
        blue_call = blue_jq.calls[0]
        with patch("config.is_job_leader", return_value=True):
            await blue_call["callback"](_context(blue_app, blue_call["data"]))
            await green_retry["callback"](_context(green_app, green_retry["data"]))
        assert len(sends) == 1
        assert not blue_db.delete_pending_alert_job("delay_42")

        # Restore does not resurrect a row the old leader claimed after listing.
        blue_db.upsert_pending_alert_job(
            "delay_race",
            kind=notifications_mod.ALERT_JOB_LIVE,
            sub_id=42,
            due_at="2020-01-01T00:00:00+00:00",
            payload={"sub_id": 42, "stream_id": "race"},
        )
        race_jq = _FakeJobQueue()
        race_app = _app(blue_db, "green", race_jq)
        original_list = blue_db.list_pending_alert_jobs

        def _list_then_claim():
            rows = original_list()
            assert blue_db.delete_pending_alert_job("delay_race")
            return rows

        raced_sends: list[str] = []

        async def _raced_send(_context) -> None:
            raced_sends.append("sent")

        with patch.object(
            blue_db, "list_pending_alert_jobs", new=_list_then_claim
        ), patch(
            "handlers.notifications._send_delayed_notification", new=_raced_send
        ):
            assert restore_pending_alert_jobs(race_app) == 1
        assert not blue_db.has_pending_alert_job("delay_race")
        race_call = race_jq.calls[0]
        with patch("config.is_job_leader", return_value=True):
            await race_call["callback"](_context(race_app, race_call["data"]))
        assert raced_sends == []

        # Other restored one-shot families use the same runtime leader gate.
        broadcasts: list[int] = []

        async def _broadcast(_context) -> None:
            broadcasts.append(1)

        broadcast_jq = _FakeJobQueue()
        _broadcast_run_once(
            broadcast_jq,
            _broadcast,
            when=0,
            data={"broadcast_id": 1},
            name="broadcast_1",
        )
        deferred: list[int] = []

        async def _deferred(_context) -> None:
            deferred.append(1)

        deferred_jq = _FakeJobQueue()
        with patch("handlers.stream_schedule.process_deferred_schedule_publish", new=_deferred):
            schedule_deferred_schedule_job(deferred_jq, 7, "2020-01-01T00:00:00+00:00")
        for queue, context in (
            (broadcast_jq, SimpleNamespace()),
            (deferred_jq, SimpleNamespace()),
        ):
            call = queue.calls[0]
            with patch("config.is_job_leader", return_value=False):
                await call["callback"](context)
            assert queue.calls[-1]["when"] == 1.0
            retry = queue.calls[-1]
            with patch("config.is_job_leader", return_value=True):
                await retry["callback"](context)
        assert broadcasts == [1]
        assert deferred == [1]

        # A resumed nonleader waits. It does not drop the unfinished AI job.
        leader = False
        resumed: list[int] = []

        async def _run(_application, job_id: int) -> None:
            resumed.append(job_id)

        real_sleep = asyncio.sleep

        async def _fast_sleep(_seconds: float) -> None:
            await real_sleep(0)

        with patch("config.is_job_leader", side_effect=lambda: leader), patch(
            "handlers.ai_clips.asyncio.sleep", new=_fast_sleep
        ):
            task = asyncio.create_task(
                ai_clips_mod._resume_when_job_leader(_run, object(), 77)
            )
            for _ in range(5):
                await real_sleep(0)
            assert resumed == [] and not task.done()
            leader = True
            await asyncio.wait_for(task, timeout=1)
        assert resumed == [77]

        # The second container waits on the shared file, then enters once.
        lock_path = Path(tmp) / "bot.db"
        entered: list[str] = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def _lock_one() -> None:
            async with ai_clips_mod._shared_job_lock("ai_clips", 88):
                entered.append("one")
                first_entered.set()
                await release_first.wait()

        async def _lock_two() -> None:
            async with ai_clips_mod._shared_job_lock("ai_clips", 88):
                entered.append("two")

        with patch("config.DATABASE_PATH", lock_path):
            one = asyncio.create_task(_lock_one())
            await asyncio.wait_for(first_entered.wait(), timeout=1)
            two = asyncio.create_task(_lock_two())
            await real_sleep(0.05)
            assert entered == ["one"]
            release_first.set()
            await asyncio.wait_for(asyncio.gather(one, two), timeout=1)
        assert entered == ["one", "two"]

        assert "_shared_job_lock" in inspect.getsource(ai_clips_mod._run_job)
        assert "_shared_job_lock" in inspect.getsource(
            ai_clips_mod._run_compilation_job
        )
        assert "_resume_when_job_leader" in inspect.getsource(
            ai_clips_mod.resume_ai_clips_jobs
        )
        assert "_resume_when_job_leader" in inspect.getsource(
            ai_clips_mod.resume_clip_compilation_jobs
        )
