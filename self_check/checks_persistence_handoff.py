"""Blue/green persistence handoff drains accepted Telegram updates before reload."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import health

ROOT = Path(__file__).resolve().parents[1]


class _Persistence:
    def __init__(self) -> None:
        self.flush_count = 0

    async def flush(self) -> None:
        self.flush_count += 1


class _Application:
    def __init__(self) -> None:
        self.update_queue: asyncio.Queue[str] = asyncio.Queue()
        self.persistence = _Persistence()
        self._Application__create_task_tasks: set[asyncio.Task[None]] = set()
        self.state: list[str] = []
        self.persisted_state: list[str] = []

    async def update_persistence(self) -> None:
        self.persisted_state = list(self.state)


def _check_drain_finishes_queue_and_handler_tasks() -> None:
    async def scenario() -> None:
        app = _Application()

        async def handle_queued_updates() -> None:
            for value, delay in (("first", 0.02), ("second", 0.01)):
                await asyncio.sleep(delay)
                app.state.append(value)
                app.update_queue.task_done()

        await app.update_queue.put("first")
        await app.update_queue.put("second")
        worker = asyncio.create_task(handle_queued_updates())

        async def nonblocking_handler() -> None:
            await asyncio.sleep(0.03)
            app.state.append("nonblocking")

        task = asyncio.create_task(nonblocking_handler())
        app._Application__create_task_tasks.add(task)
        task.add_done_callback(app._Application__create_task_tasks.discard)

        await health._drain_persistence_for_deploy(app, timeout=1.0)
        await worker

        assert sorted(app.state) == ["first", "nonblocking", "second"], app.state
        assert app.persisted_state == app.state
        assert app.persistence.flush_count == 1

    asyncio.run(scenario())


def _check_drain_timeout_does_not_flush() -> None:
    async def scenario() -> None:
        app = _Application()
        await app.update_queue.put("unfinished")
        try:
            await health._drain_persistence_for_deploy(app, timeout=0.01)
        except TimeoutError:
            pass
        else:
            raise AssertionError("an unfinished update must fail the handoff")
        assert app.persistence.flush_count == 0

    asyncio.run(scenario())


def _check_handoff_gate_and_resume() -> None:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    old_loop = health._tg_webhook_loop
    old_app = health._tg_webhook_app
    handler = SimpleNamespace(headers={}, rfile=None)
    try:
        app = _Application()
        health.register_telegram_webhook_bridge(loop, app)
        with (
            patch.object(health, "_internal_persist_authorized", return_value=True),
            patch.object(health, "_drain_persistence_for_deploy", new=AsyncMock()),
        ):
            status, _ = health._handle_persistence_handoff(handler)
        assert status == 200
        assert not health._telegram_webhook_accepting()
        assert health._handle_telegram_webhook_post(handler)[0] == 503

        with patch.object(health, "_internal_persist_authorized", return_value=True):
            status, _ = health._handle_persistence_resume(handler)
        assert status == 200
        assert health._telegram_webhook_accepting()

        with (
            patch.object(health, "_internal_persist_authorized", return_value=True),
            patch.object(
                health,
                "_drain_persistence_for_deploy",
                new=AsyncMock(side_effect=RuntimeError("drain failed")),
            ),
            patch.object(health.logger, "exception"),
        ):
            status, _ = health._handle_persistence_handoff(handler)
        assert status == 500
        assert health._telegram_webhook_accepting(), "failure must reopen old-active intake"
    finally:
        health._set_telegram_webhook_accepting(True)
        health._tg_webhook_loop = old_loop
        health._tg_webhook_app = old_app
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def _check_deploy_order_and_rollback() -> None:
    source = (ROOT / "scripts" / "vps-deploy.sh").read_text(encoding="utf-8")
    rollback_at = source.index("restore_active_persistence_intake() {")
    trap_at = source.index("trap restore_active_persistence_intake EXIT")
    drain_at = source.index('if bot_handoff_persistence "$ACTIVE_PORT"')
    recreate_at = source.index(
        'docker compose -f "$COMPOSE_FILE" up -d --no-deps --force-recreate "$IDLE_SVC"',
        drain_at,
    )
    flip_at = source.index('bot_write_nginx_upstream "$IDLE_COLOR"', recreate_at)
    # Stop old color before leader flip so mixed-version jobs never dual-run.
    stop_at = source.index(
        'docker compose -f "$COMPOSE_FILE" stop "$ACTIVE_SVC"', flip_at
    )
    leader_at = source.index('bot_write_leader_file "$IDLE_COLOR"', stop_at)
    assert trap_at < drain_at < recreate_at < flip_at < stop_at < leader_at
    assert 'bot_resume_persistence "$ACTIVE_PORT"' in source[rollback_at:drain_at]
    assert "PERSISTENCE_DRAINED=0" in source[flip_at:leader_at]
    assert "LEGACY_ACTIVE_STOPPED=0" in source[flip_at:leader_at]
    assert 'docker compose -f "$COMPOSE_FILE" start "$ACTIVE_SVC"' in source[
        rollback_at:drain_at
    ]

    legacy_at = source.index('if [[ "$handoff_rc" -eq 3 ]]')
    legacy_end = source.index("  else", legacy_at)
    legacy = source[legacy_at:legacy_end]
    assert 'bot_flush_persistence "$ACTIVE_PORT"' not in legacy
    idle_stop_at = legacy.index('stop "$IDLE_SVC"')
    gate_at = legacy.index('bot_write_nginx_upstream "$IDLE_COLOR"')
    active_stop_at = legacy.index('stop --timeout 65 "$ACTIVE_SVC"')
    assert idle_stop_at < gate_at < active_stop_at

    main = (ROOT / "main.py").read_text(encoding="utf-8")
    pause_at = main.index("mark_not_ready()")
    stop_at = main.index("await app.stop()", pause_at)
    assert pause_at < stop_at, "graceful shutdown must close intake before PTB drains"


def run() -> None:
    _check_drain_finishes_queue_and_handler_tasks()
    _check_drain_timeout_does_not_flush()
    _check_handoff_gate_and_resume()
    _check_deploy_order_and_rollback()
    print("  blue/green persistence handoff OK")
