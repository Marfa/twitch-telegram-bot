import asyncio
import logging
import signal

from analytics import capture_exception, init_analytics, shutdown_analytics
from net_ipv4 import install_ipv4_getaddrinfo

install_ipv4_getaddrinfo()

from bot import build_application
from config import (
    DATABASE_PATH,
    DATABASE_URL,
    TELEGRAM_BOT_TOKEN,
    is_telegram_webhook_mode,
    validate,
)
from db import open_database
from health import mark_not_ready, start_health_server
from log_format import install_logging
from telegram_retry import install_telegram_retry_after
from tracing import init_tracing, shutdown_tracing
from twitch import TwitchClient

install_logging()
logging.getLogger("httpx").setLevel(logging.WARNING)

_ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "my_chat_member",
    "pre_checkout_query",
]


def _run_webhook(app) -> None:
    """PTB lifecycle without polling; updates arrive via health /telegram/webhook."""
    log = logging.getLogger(__name__)
    stop_event = asyncio.Event()

    async def _runner() -> None:
        await app.initialize()
        # initialize() does not call post_init — only run_polling/run_webhook do.
        if app.post_init:
            await app.post_init(app)
        await app.start()
        log.info("webhook mode: processing update_queue (no getUpdates)")
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGABRT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                # Windows / restricted loops — PTB default path unused here.
                pass
        await stop_event.wait()
        log.info("webhook mode: stop signal received")
        mark_not_ready()
        await app.stop()
        if app.post_stop:
            await app.post_stop(app)
        await app.shutdown()
        if app.post_shutdown:
            await app.post_shutdown(app)

    asyncio.run(_runner())


def main() -> None:
    start_health_server()
    validate()
    init_analytics()
    # Before init_tracing so the span covers the waited retry, not just the 429.
    install_telegram_retry_after()
    init_tracing()
    log = logging.getLogger(__name__)
    if DATABASE_URL:
        log.info("Using PostgreSQL (DATABASE_URL)")
    else:
        log.info("DATABASE_PATH=%s", DATABASE_PATH.resolve())
    db = open_database(DATABASE_PATH, DATABASE_URL)
    twitch = TwitchClient()
    app = build_application(TELEGRAM_BOT_TOKEN, db, twitch)
    try:
        if is_telegram_webhook_mode():
            _run_webhook(app)
        else:
            # Keep updates queued during short deploys so mid-restart taps still run.
            app.run_polling(
                allowed_updates=_ALLOWED_UPDATES,
                drop_pending_updates=False,
                # One getMe timeout at boot must not abort startup; stay under deploy health wait.
                bootstrap_retries=3,
            )
    except Exception as exc:
        capture_exception(exc, properties={"stage": "run_bot"})
        raise
    finally:
        shutdown_tracing()
        shutdown_analytics()


if __name__ == "__main__":
    main()
