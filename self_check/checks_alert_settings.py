"""ALERT_SETTING_ORDER must match Extras, edit menu, and subscription list."""

from __future__ import annotations

from db.models import Subscription
from alert_settings import ALERT_SETTING_ORDER, EDIT_FIELD
from handlers.subscriptions import _format_sub_line
from i18n import (
    SUPPORTED_LOCALES,
    advanced_options_keyboard,
    edit_options_keyboard,
    t,
    t_bullet,
)


def _advopt_ids(markup) -> list[str]:
    out: list[str] = []
    for row in markup.inline_keyboard:
        for btn in row:
            data = btn.callback_data or ""
            if data.startswith("advopt:toggle:"):
                tid = data.rsplit(":", 1)[-1]
                if tid == "apply_defaults":
                    continue
                out.append(tid)
    return out


def _edit_setting_ids(markup, sub_id: int = 1) -> list[str]:
    prefix = f"edit_f:{sub_id}:"
    field_to_sid = {v: k for k, v in EDIT_FIELD.items()}
    out: list[str] = []
    for row in markup.inline_keyboard:
        for btn in row:
            data = btn.callback_data or ""
            if not data.startswith(prefix):
                continue
            field = data[len(prefix) :]
            sid = field_to_sid.get(field)
            if sid:
                out.append(sid)
    return out


def _assert_subsequence(found: list[str], canonical: tuple[str, ...]) -> None:
    expected = [s for s in canonical if s in found]
    assert found == expected, f"order {found!r} != {expected!r} (from {canonical})"


def _list_markers(lang: str) -> dict[str, str]:
    return {
        "image": t_bullet("image_before_note", lang),
        "strip": t("sub_list_strip_yes", lang),
        "ignore": t_bullet("ignore_keywords_yes_note", lang, keywords="spoiler"),
        "delay": t_bullet("delay_yes_note", lang, minutes=5),
        "end_edit": t("sub_list_end_edit_yes", lang),
        "repeat": t("sub_list_repeat_mute", lang, minutes=10),
        "delete": t("sub_list_delete_yes", lang),
        "pin": t("sub_list_pin_yes", lang),
        "buttons": t("sub_list_custom_buttons", lang, count=1),
        "live_remind": t("sub_list_live_remind_yes", lang),
        "top_donations": t("sub_list_top_donations_yes", lang),
        "preview": t_bullet("preview_off", lang),
        "schedule_cancel": t("sub_list_schedule_cancel_yes", lang),
        "multistream": t("sub_list_multistream", lang, count=1),
    }


def _found_setting_ids(line: str, markers: dict[str, str]) -> list[str]:
    hits = [(line.find(text), sid) for sid, text in markers.items() if text in line]
    hits.sort()
    return [sid for _, sid in hits]


def _sample_sub(**overrides: object) -> Subscription:
    base: dict[str, object] = {
        "id": 1,
        "owner_id": 1,
        "twitch_username": "orderchan",
        "twitch_user_id": "uid_order",
        "message_template": "hi https://twitch.tv/orderchan",
        "dest_type": "channel",
        "chat_id": -1001,
        "thread_id": None,
        "enabled": True,
        "delete_previous": True,
        "notify_delete_fail": False,
        "disable_link_preview": False,
        "disable_notification": False,
        "strip_name_mentions": True,
        "attach_chat_button": True,
        "attach_live_remind_button": False,
        "custom_buttons": '[{"text":"Go","url":"https://example.com"}]',
        "multistream_channels": "[]",
        "delay_minutes": 5,
        "suppress_repeat_minutes": 10,
        "schedule_reminder_minutes": 0,
        "schedule_reminder_configured": False,
        "notify_on_live": True,
        "notify_on_end": False,
        "notify_on_category_change": False,
        "ignore_keywords": "spoiler",
        "use_global_ignore": False,
        "image_file_id": "photo_file_id",
        "image_position": "before",
        "notify_cooldown_until": None,
        "last_message_id": None,
        "last_schedule_reminder_segment_id": None,
        "from_twitch_sync": False,
        "from_watch_suggest": False,
        "sync_user_edited": False,
        "category_watch_prefs": "{}",
        "category_watch_live_ids": "[]",
        "category_watch_primed": False,
        "delete_other_alerts": False,
        "pin_message": True,
        "is_demo": False,
        "trial_paused": False,
        "delivery_paused": False,
    }
    base.update(overrides)
    return Subscription(**base)  # type: ignore[arg-type]


def check_button_style_options() -> None:
    """Per-button color is parsed from the create/edit line; no separate picker."""
    from custom_buttons import (
        delivery_button_style,
        dump_custom_buttons,
        normalize_button_style,
        parse_button_line,
        parse_custom_buttons,
        styled_inline_button,
    )

    assert normalize_button_style("primary") == "primary"
    assert normalize_button_style("BLUE") == ""
    assert normalize_button_style("default") == ""
    assert normalize_button_style(None) == ""

    btn = styled_inline_button("Go", url="https://example.com", style="danger")
    assert (btn.api_kwargs or {}).get("style") == "danger"
    plain = styled_inline_button("Go", url="https://example.com")
    assert not plain.api_kwargs
    with_icon = styled_inline_button(
        "Go",
        url="https://example.com",
        icon_custom_emoji_id="5368324170671202286",
    )
    assert with_icon.icon_custom_emoji_id == "5368324170671202286"

    adv_off = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_delay=False,
        want_repeat=False,
        want_delete=False,
        want_pin=False,
        want_chat=False,
        want_buttons=False,
        want_live_remind=False,
        want_streamer_topic=False,
        show_buttons=True,
        show_live_remind=True,
        show_streamer_topic=True,
        advanced_expanded=False,
    )
    adv_cbs = [(b.callback_data or "") for row in adv_off.inline_keyboard for b in row]
    assert "advopt:section:advanced" in adv_cbs
    assert "advopt:toggle:streamer_topic" not in adv_cbs  # collapsed under section
    assert "advopt:draft" not in adv_cbs
    assert "advopt:next" in adv_cbs
    adv_open = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_delay=False,
        want_repeat=False,
        want_delete=False,
        want_pin=False,
        want_chat=False,
        want_buttons=False,
        want_live_remind=False,
        want_streamer_topic=False,
        show_buttons=True,
        show_live_remind=True,
        show_streamer_topic=True,
        advanced_expanded=True,
    )
    open_cbs = [(b.callback_data or "") for row in adv_open.inline_keyboard for b in row]
    assert "advopt:toggle:streamer_topic" in open_cbs
    assert open_cbs.index("advopt:section:advanced") < open_cbs.index(
        "advopt:toggle:streamer_topic"
    )
    assert open_cbs.index("advopt:toggle:streamer_topic") < open_cbs.index("advopt:next")
    from i18n import dest_keyboard

    dest_cbs = [
        (b.callback_data or "") for row in dest_keyboard("en").inline_keyboard for b in row
    ]
    assert "dest:draft" not in dest_cbs
    assert "dest:channel" in dest_cbs
    assert "dest:group" in dest_cbs
    assert "dest:chat" not in dest_cbs
    early_cbs = [
        (b.callback_data or "")
        for row in dest_keyboard("en", early=True).inline_keyboard
        for b in row
    ]
    assert "dest:skip" in early_cbs
    assert "dest:draft" not in early_cbs
    early_required_cbs = [
        (b.callback_data or "")
        for row in dest_keyboard("en", early=True, allow_skip=False).inline_keyboard
        for b in row
    ]
    assert "dest:skip" not in early_required_cbs
    assert "dest:dm" in early_required_cbs
    cont_cbs = [
        (b.callback_data or "")
        for row in dest_keyboard("en", show_continue=True).inline_keyboard
        for b in row
    ]
    assert "dest:draft" not in cont_cbs
    assert cont_cbs[-1] == "dest:continue"
    # Silent publication lives in the main block, not on the dest screen.
    adv_silent = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_delay=False,
        want_repeat=False,
        want_delete=False,
        want_chat=False,
        want_silent=True,
        show_silent=True,
        advanced_expanded=True,
    )
    silent_cbs = [
        (b.callback_data or "") for row in adv_silent.inline_keyboard for b in row
    ]
    assert "advopt:toggle:silent" in silent_cbs
    assert silent_cbs.index("advopt:toggle:silent") < silent_cbs.index(
        "advopt:section:advanced"
    )
    assert silent_cbs.index("advopt:toggle:silent") < silent_cbs.index("advopt:next")
    adv_no_silent = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_delay=False,
        want_repeat=False,
        want_delete=False,
        want_chat=False,
        show_silent=False,
        advanced_expanded=True,
    )
    assert "advopt:toggle:silent" not in [
        (b.callback_data or "") for row in adv_no_silent.inline_keyboard for b in row
    ]
    assert not any("silent" in c for c in dest_cbs), dest_cbs
    for loc in SUPPORTED_LOCALES:
        assert t("advanced_options_silent", loc)
    from db.models import Subscription

    draft = Subscription(
        id=1,
        owner_id=1,
        twitch_username="x",
        twitch_user_id="1",
        message_template="hi",
        dest_type="unset",
        chat_id=0,
        thread_id=None,
        enabled=False,
        delete_previous=False,
        notify_delete_fail=False,
        disable_link_preview=False,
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
    )
    assert not draft.destination_ready()
    def _style_cbs(markup) -> list[str]:
        return [
            (b.callback_data or "")
            for row in markup.inline_keyboard
            for b in row
            if (b.callback_data or "").startswith("advopt:style:")
            or (b.callback_data or "").endswith(":button_style")
        ]

    assert _style_cbs(adv_off) == []

    adv_on = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_delay=False,
        want_repeat=False,
        want_delete=False,
        want_pin=False,
        want_chat=False,
        want_buttons=True,
        want_live_remind=True,
        show_live_remind=True,
        button_style="success",
        show_buttons=True,
        advanced_expanded=True,
    )
    assert _style_cbs(adv_on) == []
    assert "advopt:toggle:buttons" in [
        (b.callback_data or "") for row in adv_on.inline_keyboard for b in row
    ]

    edit = edit_options_keyboard(
        1,
        "en",
        dest_type="dm",
        custom_buttons_count=1,
        show_custom_buttons=True,
        show_advanced=True,
        button_style="primary",
    )
    assert _style_cbs(edit) == []
    assert not any(
        (b.callback_data or "") == "edit_f:1:button_style"
        for row in edit.inline_keyboard
        for b in row
    )

    parsed = parse_button_line("Go | https://example.com | Green")
    assert parsed is not None and parsed["style"] == "success"
    dumped = dump_custom_buttons([parsed])
    stored = parse_custom_buttons(dumped)[0]
    assert stored["style"] == "success"
    assert delivery_button_style(stored, legacy_style="danger") == "success"
    legacy = parse_custom_buttons(
        '[{"text":"Go","url":"https://example.com"}]'
    )[0]
    assert "style" not in legacy
    assert delivery_button_style(legacy, legacy_style="danger") == "danger"
    fresh = parse_custom_buttons(
        dump_custom_buttons(
            [{"text": "Go", "url": "https://example.com", "style": ""}]
        )
    )[0]
    assert fresh["style"] == ""
    assert delivery_button_style(fresh, legacy_style="danger") == ""

    for loc in SUPPORTED_LOCALES:
        prompt = t("custom_buttons_prompt", loc, max=10)
        assert "https://example.com" in prompt
        assert t("custom_buttons_prompt_empty", loc, max=10)
        assert t("custom_buttons_input_prompt", loc)
        assert t("custom_buttons_invalid", loc)


def check_alert_setting_order() -> None:
    assert ALERT_SETTING_ORDER == (
        "image",
        "strip",
        "ignore",
        "categories",
        "delay",
        "end_edit",
        "repeat",
        "repeats",
        "overlap",
        "delete",
        "pin",
        "buttons",
        "live_remind",
        "top_donations",
        "preview",
        "schedule_remind",
        "schedule_block_repeats",
        "schedule_cancel",
        "multistream",
        "collab",
    )
    assert set(EDIT_FIELD) == set(ALERT_SETTING_ORDER)
    assert EDIT_FIELD["categories"] == "category_filter"

    from alert_settings import ADVOPT_ADVANCED_IDS, ADVOPT_MAIN_IDS

    adv_collapsed = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_categories=False,
        want_delay=False,
        want_repeat=False,
        want_overlap=True,
        want_delete=False,
        want_pin=False,
        want_chat=False,
        want_buttons=False,
        want_live_remind=False,
        want_top_donations=False,
        want_preview=False,
        want_schedule_block_repeats=False,
        want_schedule_cancel=False,
        want_multistream=False,
        show_categories=True,
        show_delay=True,
        show_repeat=True,
        show_repeats=True,
        show_overlap=True,
        show_buttons=True,
        show_live_remind=True,
        show_top_donations=True,
        show_preview=True,
        show_schedule_remind=False,
        show_schedule_block_repeats=True,
        show_schedule_cancel=True,
        show_multistream=True,
        advanced_expanded=False,
    )
    collapsed_cbs = [
        b.callback_data or ""
        for row in adv_collapsed.inline_keyboard
        for b in row
    ]
    assert "advopt:section:advanced" in collapsed_cbs
    assert _advopt_ids(adv_collapsed) == [
        sid
        for sid in ALERT_SETTING_ORDER
        if sid in ADVOPT_MAIN_IDS and sid != "schedule_remind"
    ]

    adv = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_categories=False,
        want_delay=False,
        want_repeat=False,
        want_overlap=True,
        want_delete=False,
        want_pin=False,
        want_chat=False,
        want_buttons=False,
        want_live_remind=False,
        want_top_donations=False,
        want_preview=False,
        want_schedule_block_repeats=False,
        want_schedule_cancel=False,
        want_multistream=False,
        show_categories=True,
        show_delay=True,
        show_repeat=True,
        show_repeats=True,
        show_overlap=True,
        show_buttons=True,
        show_live_remind=True,
        show_top_donations=True,
        show_preview=True,
        show_schedule_remind=False,
        show_schedule_block_repeats=True,
        show_schedule_cancel=True,
        show_multistream=True,
        show_collab=True,
        advanced_expanded=True,
    )
    # Expanded keyboard: main toggles first, then advanced (each group keeps ALERT_SETTING_ORDER).
    expected_expanded = [
        sid
        for sid in ALERT_SETTING_ORDER
        if sid in ADVOPT_MAIN_IDS and sid != "schedule_remind"
    ] + [
        sid
        for sid in ALERT_SETTING_ORDER
        if sid in ADVOPT_ADVANCED_IDS and sid not in ("schedule_remind", "end_edit")
    ]
    assert _advopt_ids(adv) == expected_expanded

    adv_end = advanced_options_keyboard(
        "en",
        want_image=False,
        want_strip=False,
        want_ignore=False,
        want_categories=False,
        want_delay=False,
        want_end_edit=False,
        want_repeat=False,
        want_delete=False,
        want_chat=False,
        show_delay=True,
        show_end_edit=True,
        show_repeat=False,
        show_live_remind=False,
        show_top_donations=True,
        advanced_expanded=True,
    )
    end_ids = _advopt_ids(adv_end)
    assert "delay" in end_ids and "end_edit" in end_ids
    assert end_ids.index("end_edit") == end_ids.index("delay") + 1
    end_labels = {
        (btn.callback_data or ""): btn.text
        for row in adv_end.inline_keyboard
        for btn in row
    }
    assert end_labels["advopt:toggle:end_edit"].startswith("⬜️ ")

    edit = edit_options_keyboard(
        1,
        "en",
        dest_type="channel",
        delete_previous=True,
        pin_message=True,
        has_image=True,
        strip_name_mentions=True,
        attach_chat_button=True,
        disable_link_preview=True,
        show_link_preview=True,
        show_advanced=True,
        show_custom_buttons=True,
        show_multistream=True,
        show_collab=True,
        show_repeats_overlap=True,
        block_overlap=True,
        block_repeat_when_last=True,
        is_upcoming=False,
    )
    assert _edit_setting_ids(edit) == [
        sid
        for sid in ALERT_SETTING_ORDER
        if sid
        not in (
            "live_remind",
            "schedule_remind",
            "schedule_block_repeats",
            "schedule_cancel",
            "top_donations",
            "end_edit",
        )
    ]
    labels = {
        (btn.callback_data or ""): btn.text
        for row in edit.inline_keyboard
        for btn in row
    }
    assert labels["edit_f:1:strip"].startswith("✅ ")
    assert "edit_f:1:chat_button" not in labels
    assert labels["edit_f:1:preview"].startswith("⬜️ ")
    assert labels["edit_f:1:delete_old"].startswith("✅ ")
    assert labels["edit_f:1:pin_message"].startswith("✅ ")
    assert "edit_f:1:delete_fail" not in labels
    assert not labels["edit_f:1:repeat"].startswith(("✅ ", "⬜️ "))

    upcoming_edit = edit_options_keyboard(
        1,
        "en",
        dest_type="dm",
        show_advanced=True,
        is_upcoming=True,
        show_live_remind=True,
        show_schedule_cancel=True,
        attach_live_remind_button=True,
        notify_on_schedule_cancel=True,
        schedule_reminder_configured=True,
        schedule_reminder_minutes=15,
        schedule_reminder_block_repeats=True,
    )
    assert _edit_setting_ids(upcoming_edit) == [
        sid
        for sid in ALERT_SETTING_ORDER
        if sid
        not in (
            "categories",
            "delay",
            "repeat",
            "repeats",
            "overlap",
            "delete",
            "pin",
            "buttons",
            "multistream",
            "collab",
            "top_donations",
            "end_edit",
        )
    ]
    upcoming_labels = {
        (btn.callback_data or ""): btn.text
        for row in upcoming_edit.inline_keyboard
        for btn in row
    }
    assert upcoming_labels["edit_f:1:live_remind"].startswith("✅ ")
    assert upcoming_labels["edit_f:1:sched_remind"].startswith("✅ ")
    assert upcoming_labels["edit_f:1:sched_block_reps"].startswith("✅ ")
    assert upcoming_labels["edit_f:1:schedule_cancel"].startswith("✅ ")
    # Cancel stays last among shared setting rows; block-repeats under remind.
    setting_ids = _edit_setting_ids(upcoming_edit)
    assert setting_ids[-1] == "schedule_cancel"
    assert setting_ids[-2] == "schedule_block_repeats"
    assert setting_ids[-3] == "schedule_remind"
    assert "edit_f:1:delay" not in upcoming_labels
    assert "edit_f:1:repeat" not in upcoming_labels
    assert "edit_f:1:top_donations" not in upcoming_labels

    end_edit = edit_options_keyboard(
        1,
        "en",
        dest_type="dm",
        show_advanced=True,
        notify_on_end=True,
        show_top_donations=True,
        top_donations=True,
    )
    end_labels = {
        (btn.callback_data or ""): btn.text
        for row in end_edit.inline_keyboard
        for btn in row
    }
    assert end_labels["edit_f:1:top_donations"].startswith("✅ ")
    assert "edit_f:1:live_remind" not in end_labels
    assert "edit_f:1:category_filter" not in end_labels
    assert end_labels["edit_f:1:end_edit"].startswith("⬜️ ")
    delay_i = next(
        i
        for i, row in enumerate(end_edit.inline_keyboard)
        if any((b.callback_data or "") == "edit_f:1:delay" for b in row)
    )
    end_edit_i = next(
        i
        for i, row in enumerate(end_edit.inline_keyboard)
        if any((b.callback_data or "") == "edit_f:1:end_edit" for b in row)
    )
    assert end_edit_i == delay_i + 1

    off = edit_options_keyboard(
        1,
        "en",
        dest_type="dm",
        attach_chat_button=False,
        disable_link_preview=False,
        show_link_preview=True,
        show_advanced=True,
    )
    off_labels = {
        (btn.callback_data or ""): btn.text
        for row in off.inline_keyboard
        for btn in row
    }
    assert "edit_f:1:chat_button" not in off_labels
    assert off_labels["edit_f:1:preview"].startswith("✅ ")

    delete_off = edit_options_keyboard(
        1,
        "en",
        dest_type="channel",
        delete_previous=False,
        show_advanced=True,
    )
    delete_labels = {
        (btn.callback_data or ""): btn.text
        for row in delete_off.inline_keyboard
        for btn in row
    }
    assert delete_labels["edit_f:1:delete_old"].startswith("⬜️ ")

    fail_on = edit_options_keyboard(
        1,
        "en",
        dest_type="channel",
        delete_previous=True,
        notify_on_category_change=True,
        schedule_reminder_configured=True,
        schedule_reminder_minutes=15,
        show_advanced=True,
    )
    fail_labels = {
        (btn.callback_data or ""): btn.text
        for row in fail_on.inline_keyboard
        for btn in row
    }
    assert "edit_f:1:delete_fail" not in fail_labels
    assert "edit_f:1:delete_other" not in fail_labels
    assert fail_labels["edit_f:1:delete_old"].startswith("✅ ")
    assert fail_labels["edit_f:1:sched_remind"].startswith("✅ ")
    assert "edit_f:1:repeat" not in fail_labels  # hidden for category alerts

    live_repeat = edit_options_keyboard(
        1,
        "en",
        dest_type="channel",
        show_advanced=True,
    )
    live_labels = {
        (btn.callback_data or ""): btn.text
        for row in live_repeat.inline_keyboard
        for btn in row
    }
    assert "edit_f:1:repeat" in live_labels
    assert not live_labels["edit_f:1:repeat"].startswith(("✅ ", "⬜️ "))
    # Test alert: only for stream alerts, below copy / copy+change.
    assert "edit_f:1:test_alert" not in live_labels
    with_test = edit_options_keyboard(
        1,
        "en",
        dest_type="dm",
        show_advanced=True,
        show_test_alert=True,
    )
    test_cbs = [
        btn.callback_data or ""
        for row in with_test.inline_keyboard
        for btn in row
    ]
    assert test_cbs[-1] == "edit_f:1:test_alert"
    assert test_cbs[-2:] == ["edit_f:1:copy_change", "edit_f:1:test_alert"]

    from i18n import edit_game_options_keyboard

    # Exclude 18+ is a checkbox in the game editor — no follow-up step.
    game_edit = edit_game_options_keyboard(
        1,
        "en",
        tags_label="any",
        viewers_label="any",
        language_label="any",
        exclude_mature=True,
    )
    game_cbs = {
        (btn.callback_data or ""): btn.text
        for row in game_edit.inline_keyboard
        for btn in row
    }
    assert set(game_cbs) == {
        "edit_g:1:tags",
        "edit_g:1:viewers",
        "edit_g:1:language",
        "edit_g:1:mature",
        "edit_g:1:delivery",
        "edit_g:1:cooldown",
    }
    assert game_cbs["edit_g:1:mature"].startswith("✅ ")
    assert "edit_g:1:delivery" in game_cbs
    off = edit_game_options_keyboard(
        1,
        "en",
        tags_label="any",
        viewers_label="any",
        language_label="any",
        exclude_mature=False,
        delivery_digest=True,
    )
    off_cbs = {
        (btn.callback_data or ""): btn.text
        for row in off.inline_keyboard
        for btn in row
    }
    assert off_cbs["edit_g:1:mature"].startswith("⬜️ ")
    assert t("watch_delivery_label_digest", "en") in off_cbs["edit_g:1:delivery"]

    markers = _list_markers("en")
    with_image = _format_sub_line(_sample_sub(), "en", 1)
    found_img = _found_setting_ids(with_image, markers)
    assert "image" in found_img
    assert "preview" not in found_img  # image forces preview off in list
    _assert_subsequence(found_img, ALERT_SETTING_ORDER)

    with_preview = _format_sub_line(
        _sample_sub(
            image_file_id=None,
            disable_link_preview=True,
        ),
        "en",
        1,
    )
    found_prev = _found_setting_ids(with_preview, markers)
    assert "preview" in found_prev
    assert "image" not in found_prev
    _assert_subsequence(found_prev, ALERT_SETTING_ORDER)

    end_line = _format_sub_line(
        _sample_sub(
            notify_on_live=False,
            notify_on_end=True,
            suppress_repeat_minutes=0,
            end_edit_live_alert=True,
        ),
        "en",
        1,
    )
    found_end = _found_setting_ids(end_line, markers)
    assert "end_edit" in found_end
    _assert_subsequence(found_end, ALERT_SETTING_ORDER)

    root = edit_options_keyboard(
        1,
        "ru",
        dest_type="channel",
        show_advanced=True,
        section="root",
        edit_values={"dest": "канал"},
    )
    root_cbs = [
        btn.callback_data or ""
        for row in root.inline_keyboard
        for btn in row
    ]
    assert root_cbs == [
        "edit_sec:1:message",
        "edit_sec:1:when",
        "edit_sec:1:look",
        "edit_sec:1:other",
        "edit_f:1:dest",
    ]
    assert root.inline_keyboard[-1][0].text == "Куда: канал"
    when = edit_options_keyboard(
        1,
        "ru",
        dest_type="channel",
        show_advanced=True,
        show_repeats_overlap=True,
        section="when",
        edit_values={"repeats": "30 мин", "delay": "сразу"},
    )
    when_labels = {
        (btn.callback_data or ""): btn.text
        for row in when.inline_keyboard
        for btn in row
    }
    assert "Повтор каждые N мин: 30 мин" in when_labels["edit_f:1:repeats"]
    assert when_labels["edit_f:1:delay"].startswith("Отложенная отправка:")
    assert when.inline_keyboard[-1][0].callback_data == "edit_sec:1:root"
    look = edit_options_keyboard(
        1,
        "ru",
        dest_type="channel",
        show_advanced=True,
        delete_previous=True,
        section="look",
        edit_values={"delete_old": "вкл"},
    )
    look_labels = {
        (btn.callback_data or ""): btn.text
        for row in look.inline_keyboard
        for btn in row
    }
    assert look_labels["edit_f:1:delete_old"].startswith("Удалять прошлые: вкл")


def check_end_alert_update() -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from end_alert_update import (
        find_live_alert_for_end_edit,
        send_media_kind,
        try_update_live_alert_for_end,
    )

    assert send_media_kind(
        image_file_id=None,
        photo_bytes=None,
        animation_bytes=None,
        video_bytes=None,
        image_photo=None,
    ) == "text"
    assert send_media_kind(
        image_file_id="AgAC",
        photo_bytes=None,
        animation_bytes=None,
        video_bytes=None,
        image_photo="AgAC",
    ) == "photo"

    live = _sample_sub(id=10, last_message_id=55, image_file_id="AgAC")
    end = _sample_sub(
        id=11,
        notify_on_live=False,
        notify_on_end=True,
        last_message_id=None,
        image_file_id=None,
    )

    class _Db:
        def get_subscriptions_by_owner(self, owner_id):
            return [live, end]

        def list_alert_delivery_log_for_subscription(self, sub_id):
            return [
                SimpleNamespace(alert_type="live", stream_id="sid-1"),
            ]

        def list_alert_history(self, owner_id, limit=80):
            return []

    found = find_live_alert_for_end_edit(_Db(), end, "sid-1")
    assert found is live
    assert find_live_alert_for_end_edit(_Db(), end, "other") is None

    bot = AsyncMock()
    bot.edit_message_caption = AsyncMock(return_value=True)
    bot.edit_message_text = AsyncMock(
        side_effect=__import__("telegram").error.BadRequest(
            "There is no text in the message to edit"
        )
    )
    edited = asyncio.run(
        try_update_live_alert_for_end(
            bot,
            _Db(),
            live,
            text="ended",
            parse_mode=None,
            reply_markup=None,
            disable_preview=True,
            end_kind="photo",
            image_file_id=None,
            image_photo=None,
            photo_bytes=None,
            animation_bytes=None,
            video_bytes=None,
        )
    )
    assert edited is not None and edited.message_id == 55
    bot.edit_message_media.assert_not_awaited()
    bot.edit_message_caption.assert_awaited()
