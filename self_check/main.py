"""Orchestrate characterization self-checks."""
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Monetization flags default off in source; self_check exercises production gates.
# Committed ciphertext .env has no private key in CI — skip decrypt (dotenv_loader).
os.environ.setdefault("DOTENV_OPTIONAL", "1")
os.environ["ENABLE_PREMIUM"] = "1"
os.environ["ENABLE_HELP"] = "1"
os.environ["ENABLE_PARTNER"] = "1"
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_FOR_SELF_CHECK")
# VPS .env may set DATABASE_PATH=/data/bot.db — not writable on a laptop.
_db_path = (os.environ.get("DATABASE_PATH") or "").strip()
if not _db_path or _db_path.startswith("/data"):
    os.environ["DATABASE_PATH"] = "data/self_check.db"

from .checks_core import check_core
from .checks_db_premium import check_db_premium
from .checks_handler_smoke import check_handler_smoke
from .checks_handlers import check_handlers
from .checks_zdt import check_zdt

_ROOT = Path(__file__).resolve().parents[1]

# dotenv may overload DATABASE_PATH from VPS ciphertext; keep checks on a local path.
import config as _cfg

if str(_cfg.DATABASE_PATH).startswith("/data"):
    _cfg.DATABASE_PATH = _ROOT / "data" / "self_check.db"
    os.environ["DATABASE_PATH"] = str(_cfg.DATABASE_PATH)


def check_undefined_names() -> None:
    """Fail on used-but-not-imported names (post-split NameError class)."""
    # A venv that is not activated leaves its ruff binary off PATH, so fall
    # back to the module in the interpreter running this check.
    ruff = shutil.which("ruff")
    cmd = [ruff] if ruff else [sys.executable, "-m", "ruff"]
    assert ruff or importlib.util.find_spec("ruff") is not None, (
        "ruff is required for F821 checks; install with: "
        "pip install -r requirements-dev.txt"
    )
    proc = subprocess.run(
        [
            *cmd,
            "check",
            "--select",
            "F821",
            "--exclude",
            ".venv",
            "--exclude",
            ".agents/skills",
            str(_ROOT),
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        "ruff F821 failed (undefined names):\n"
        f"{proc.stdout}{proc.stderr}"
    )


def check_product_flags() -> None:
    """self_check forces flags on; off paths unlock features / hide UI."""
    import config as cfg

    assert cfg.ENABLE_PREMIUM is True
    assert cfg.ENABLE_HELP is True
    assert cfg.ENABLE_PARTNER is True
    assert cfg.paid_features_free() is False
    assert cfg.show_premium_ui() is True
    assert cfg.show_help_button() is True
    assert cfg.show_partner_ui() is True
    saved = (cfg.ENABLE_PREMIUM, cfg.ENABLE_HELP, cfg.ENABLE_PARTNER)
    try:
        cfg.ENABLE_PREMIUM = False
        cfg.ENABLE_HELP = True
        assert cfg.paid_features_free() is True
        assert cfg.show_premium_ui() is False
        cfg.ENABLE_PREMIUM = True
        cfg.ENABLE_HELP = False
        assert cfg.paid_features_free() is True
        assert cfg.show_help_button() is False
        assert cfg.show_premium_ui() is False
        cfg.ENABLE_PARTNER = False
        assert cfg.show_partner_ui() is False
    finally:
        cfg.ENABLE_PREMIUM, cfg.ENABLE_HELP, cfg.ENABLE_PARTNER = saved


def check_dotenv_loader() -> None:
    """Plaintext load + encrypted-without-key fails closed (unless DOTENV_OPTIONAL)."""
    import tempfile

    from dotenv_loader import (
        apply_env_pairs,
        load_dotenv,
        parse_env_text,
        text_has_ciphertext,
    )

    pairs = parse_env_text('FOO=bar\n# c\nQUOTED="x y"\n')
    assert pairs == {"FOO": "bar", "QUOTED": "x y"}
    assert text_has_ciphertext('A=encrypted:abc\nDOTENV_PUBLIC_KEY="pub"\n')
    assert not text_has_ciphertext('A=plain\nDOTENV_PUBLIC_KEY="pub"\n')

    saved_optional = os.environ.get("DOTENV_OPTIONAL")
    saved_ci = os.environ.get("CI")
    try:
        os.environ.pop("DOTENV_OPTIONAL", None)
        os.environ.pop("CI", None)

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("SELFCHECK_DOTENV_PLAIN=ok\n", encoding="utf-8")
            os.environ.pop("SELFCHECK_DOTENV_PLAIN", None)
            load_dotenv(env_path)
            assert os.environ.get("SELFCHECK_DOTENV_PLAIN") == "ok"
            os.environ.pop("SELFCHECK_DOTENV_PLAIN", None)

            env_path.write_text(
                'DOTENV_PUBLIC_KEY="02deadbeef"\n'
                "SELFCHECK_DOTENV_SECRET=encrypted:notarealcipher\n",
                encoding="utf-8",
            )
            os.environ.pop("SELFCHECK_DOTENV_SECRET", None)
            try:
                load_dotenv(env_path)
                raise AssertionError("expected RuntimeError for undecryptable .env")
            except RuntimeError as exc:
                assert "Encrypted values" in str(exc)
                assert "Bitwarden" in str(exc)

            os.environ["DOTENV_OPTIONAL"] = "1"
            load_dotenv(env_path)  # soft-skip: must not raise or inject ciphertext
            assert os.environ.get("SELFCHECK_DOTENV_SECRET") in (None, "")

            apply_env_pairs({"DOTENV_PRIVATE_KEY": "should-not-apply"}, overload=True)
            assert os.environ.get("DOTENV_PRIVATE_KEY") != "should-not-apply"
    finally:
        if saved_optional is None:
            os.environ.pop("DOTENV_OPTIONAL", None)
        else:
            os.environ["DOTENV_OPTIONAL"] = saved_optional
        if saved_ci is None:
            os.environ.pop("CI", None)
        else:
            os.environ["CI"] = saved_ci


def main() -> None:
    check_undefined_names()
    check_product_flags()
    check_dotenv_loader()
    from .checks_log_format import run as check_log_format

    check_log_format()
    check_core()
    check_zdt()
    from .checks_persistence_handoff import run as check_persistence_handoff

    check_persistence_handoff()
    check_db_premium()
    check_handlers()
    from .checks_group_chat import check_group_chat

    check_group_chat()
    check_handler_smoke()
    from .checks_callback_wiring import check_callback_wiring
    from .checks_flow_nav import check_flow_nav
    from .checks_alert_settings import (
        check_alert_setting_order,
        check_button_style_options,
    )

    check_flow_nav()
    check_callback_wiring()
    from .checks_menu_panels import run as check_menu_panels

    check_menu_panels()
    check_alert_setting_order()
    check_button_style_options()
    from .checks_alert_repeats import check_alert_repeats

    check_alert_repeats()
    from .checks_multistream import (
        check_multistream_dump_roundtrip,
        check_multistream_parse_urls,
        check_multistream_prompt_i18n_format,
        check_multistream_status_placeholders,
        check_tiktok_429_backoff,
        check_youtube_live_probe_quota,
        check_youtube_test_alert_uses_past_broadcast,
    )

    check_multistream_parse_urls()
    check_tiktok_429_backoff()
    check_youtube_live_probe_quota()
    check_youtube_test_alert_uses_past_broadcast()
    from net_ipv4 import install_ipv4_getaddrinfo
    import socket

    install_ipv4_getaddrinfo()
    infos = socket.getaddrinfo("localhost", 80, type=socket.SOCK_STREAM)
    assert infos and all(item[0] == socket.AF_INET for item in infos)
    check_multistream_dump_roundtrip()
    check_multistream_status_placeholders()
    check_multistream_prompt_i18n_format()
    from .checks_stream_platforms import (
        check_external_stream_parse_urls,
        check_external_user_id_roundtrip,
        check_external_live_stream_id_stable,
        check_external_probe_failure_logging,
        check_external_subscription_db,
        check_kick_vk_test_alert_payloads,
        check_external_alert_caps_and_youtube_fields,
    )

    check_external_stream_parse_urls()
    check_external_user_id_roundtrip()
    check_external_live_stream_id_stable()
    check_external_probe_failure_logging()
    check_external_subscription_db()
    check_kick_vk_test_alert_payloads()
    check_external_alert_caps_and_youtube_fields()
    from .checks_twitch_teams import (
        check_twitch_team_db_roundtrip,
        check_twitch_team_not_external,
        check_twitch_team_url_parse,
    )

    check_twitch_team_url_parse()
    check_twitch_team_not_external()
    check_twitch_team_db_roundtrip()
    from .checks_top_donations import check_top_donations

    check_top_donations()
    from .checks_stream_defaults import run as check_stream_defaults

    check_stream_defaults()
    from .checks_dm_topics import run as check_dm_topics

    check_dm_topics()
    from .checks_drops import run as check_drops

    check_drops()
    from .checks_release import run as check_release

    check_release()
    from .checks_giveaways import run as check_giveaways

    check_giveaways()
    from .checks_faceit import run as check_faceit

    check_faceit()
    from .checks_knockads import run as check_knockads

    check_knockads()
    from .checks_giveaway_watch import run as check_giveaway_watch

    check_giveaway_watch()
    from .checks_steam_library import run as check_steam_library

    check_steam_library()
    from .checks_startup import run as check_startup

    check_startup()
    from .checks_discord import run as check_discord

    check_discord()
    from .checks_outbound_webhook import run as check_outbound_webhook

    check_outbound_webhook()
    from .checks_max_bot import run as check_max_bot

    check_max_bot()
    from .checks_tracing import run as check_tracing

    check_tracing()
    from .checks_telegram_retry import run as check_telegram_retry

    check_telegram_retry()
    from .checks_telegram_dm_boundary import run as check_telegram_dm_boundary

    check_telegram_dm_boundary()
    from .checks_request_context import run as check_request_context

    check_request_context()
    from .checks_helix_budget import run as check_helix_budget

    check_helix_budget()
    from .checks_deploy_maintenance import run as check_deploy_maintenance

    check_deploy_maintenance()
    print("ok")


if __name__ == "__main__":
    main()
