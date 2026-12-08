"""FACEIT client + subscription helpers (characterization)."""
from __future__ import annotations

from db.models import (
    Subscription,
    alert_type_from_payload,
    is_faceit_match_sub,
    migrate_sub_fields_for_alert_type,
)


def check_faceit_alert_type_helpers() -> None:
    assert (
        alert_type_from_payload(
            {
                "faceit_player_id": "abc",
                "notify_faceit_match_ready": True,
            }
        )
        == "faceit_match"
    )
    fields = migrate_sub_fields_for_alert_type(
        {
            "notify_on_live": True,
            "notify_on_end": False,
            "dest_type": "dm",
        },
        "faceit_match",
    )
    assert fields["notify_on_live"] is False
    assert fields["notify_faceit_match_ready"] is True
    assert fields["notify_faceit_match_finished"] is True

    sub = Subscription(
        id=1,
        owner_id=1,
        twitch_username="player",
        twitch_user_id="faceit:abc",
        message_template="x",
        dest_type="dm",
        chat_id=1,
        thread_id=None,
        enabled=True,
        delete_previous=False,
        notify_delete_fail=False,
        disable_link_preview=True,
        strip_name_mentions=False,
        attach_chat_button=False,
        attach_live_remind_button=False,
        custom_buttons="[]",
        multistream_channels="[]",
        delay_minutes=0,
        suppress_repeat_minutes=0,
        schedule_reminder_minutes=0,
        schedule_reminder_configured=False,
        notify_on_live=False,
        notify_on_end=False,
        notify_on_category_change=False,
        faceit_player_id="abc",
        notify_faceit_match_ready=True,
        notify_faceit_match_finished=False,
    )
    assert is_faceit_match_sub(sub)
    sub2 = Subscription(
        id=2,
        owner_id=1,
        twitch_username="streamer",
        twitch_user_id="123",
        message_template="{faceit_elo}",
        dest_type="dm",
        chat_id=1,
        thread_id=None,
        enabled=True,
        delete_previous=False,
        notify_delete_fail=False,
        disable_link_preview=True,
        strip_name_mentions=False,
        attach_chat_button=False,
        attach_live_remind_button=False,
        custom_buttons="[]",
        multistream_channels="[]",
        delay_minutes=0,
        suppress_repeat_minutes=0,
        schedule_reminder_minutes=0,
        schedule_reminder_configured=False,
        notify_on_live=True,
        notify_on_end=False,
        notify_on_category_change=False,
        faceit_player_id="abc",
        faceit_nickname="nick",
        notify_faceit_match_ready=False,
        notify_faceit_match_finished=False,
    )
    assert not is_faceit_match_sub(sub2)


def check_faceit_module_exports() -> None:
    import faceit as faceit_api
    from config import FACEIT_FEATURE_ENABLED
    from handlers import faceit_matches

    assert faceit_api.DEFAULT_GAME == "cs2"
    assert "cs2" in faceit_api.SUPPORTED_GAMES
    assert faceit_matches.FACEIT_BETA_ID == "faceit-matches"
    assert callable(faceit_matches.check_faceit_matches)
    assert callable(faceit_matches.open_faceit_hub)
    assert callable(faceit_matches.start_edit_faceit)
    # Ship dark until App Studio key + explicit launch.
    assert FACEIT_FEATURE_ENABLED is False


def check_faceit_i18n_keys() -> None:
    from i18n import t

    for lang in ("ru", "en"):
        assert t("alert_type_faceit", lang)
        assert t("faceit_hub_streamer", lang)
        assert t("faceit_hub_digest", lang)
        assert t("edit_faceit", lang)
        assert t("faceit_twitch_clear", lang)
        drops = t("alert_type_drops", lang)
        assert "Drops" in drops or "drops" in drops.lower()
        assert "New" in drops or "Нов" in drops or "Nov" in drops
        assert t("topic_name_faceit_match", lang)


def run() -> None:
    check_faceit_alert_type_helpers()
    check_faceit_module_exports()
    check_faceit_i18n_keys()
