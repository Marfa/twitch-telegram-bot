"""Shared Extras / edit / subscription-list order for alert option rows.

Edit-only rows (template, image_del, schedule, dest, …) stay outside
this tuple. List always leads with alert type and ends with dest/thread.
"""

from __future__ import annotations

# Canonical order for advanced options shared by create Extras, edit menu, and
# _format_sub_line (when the setting is active / shown).
ALERT_SETTING_ORDER: tuple[str, ...] = (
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

# Extras keyboard: main rows always visible; advanced rows behind section toggle.
ADVOPT_MAIN_IDS: frozenset[str] = frozenset(
    {
        "image",
        "strip",
        "live_remind",
        "top_donations",
        "preview",
        "schedule_remind",
        "schedule_block_repeats",
    }
)
ADVOPT_ADVANCED_IDS: frozenset[str] = frozenset(
    {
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
        "schedule_cancel",
        "multistream",
        "collab",
        "streamer_topic",
    }
)

# advopt:toggle:<id> — same as ALERT_SETTING_ORDER ids.
# edit_f:<sub_id>:<field> for the primary row of each setting.
EDIT_FIELD: dict[str, str] = {
    "image": "image",
    "strip": "strip",
    "ignore": "ignore_keywords",
    "categories": "category_filter",
    "delay": "delay",
    "end_edit": "end_edit",
    "repeat": "repeat",
    "repeats": "repeats",
    "overlap": "overlap",
    "delete": "delete_old",
    "pin": "pin_message",
    "buttons": "custom_buttons",
    "live_remind": "live_remind",
    "top_donations": "top_donations",
    "preview": "preview",
    "schedule_remind": "sched_remind",
    "schedule_block_repeats": "sched_block_reps",
    "schedule_cancel": "schedule_cancel",
    "multistream": "multistream",
    "collab": "collab",
}

# Subscription edit menu sections. Create extras and the defaults editor stay flat.
EDIT_FIELD_SECTION: dict[str, str] = {
    "template": "message",
    "image": "message",
    "image_del": "message",
    "strip": "message",
    "preview": "message",
    "custom_buttons": "message",
    "ignore_keywords": "when",
    "category_filter": "when",
    "delay": "when",
    "end_edit": "when",
    "repeat": "when",
    "repeats": "when",
    "overlap": "when",
    "sched_remind": "when",
    "sched_block_reps": "when",
    "schedule_cancel": "when",
    "multistream": "when",
    "collab": "when",
    "delete_old": "look",
    "pin_message": "look",
    "live_remind": "look",
    "top_donations": "look",
    "apply_defaults": "other",
    "change_type": "other",
    "copy": "other",
    "copy_change": "other",
    "test_alert": "other",
    "dest": "root",
}
EDIT_SECTION_ORDER: tuple[str, ...] = ("message", "when", "look", "other")
EDIT_SECTION_TITLE_KEY: dict[str, str] = {
    "message": "edit_sec_message",
    "when": "edit_sec_when",
    "look": "edit_sec_look",
    "other": "edit_sec_other",
}
EDIT_SHORT_LABEL_KEY: dict[str, str] = {
    "template": "edit_template",
    "image": "advanced_options_image",
    "strip": "advanced_options_strip",
    "preview": "advanced_options_preview",
    "custom_buttons": "advanced_options_buttons",
    "ignore_keywords": "advanced_options_ignore",
    "category_filter": "advanced_options_categories",
    "delay": "advanced_options_delay",
    "end_edit": "advanced_options_end_edit",
    "repeat": "advanced_options_repeat",
    "repeats": "advanced_options_repeats",
    "overlap": "advanced_options_overlap",
    "sched_remind": "edit_schedule_reminder",
    "sched_block_reps": "advanced_options_schedule_block_repeats",
    "schedule_cancel": "advanced_options_schedule_cancel",
    "multistream": "advanced_options_multistream",
    "collab": "advanced_options_collab",
    "delete_old": "advanced_options_delete",
    "pin_message": "advanced_options_pin",
    "live_remind": "advanced_options_live_remind",
    "top_donations": "advanced_options_top_donations",
    "apply_defaults": "edit_apply_defaults",
}

ADVOPT_LABEL_KEY: dict[str, str] = {
    "image": "advanced_options_image",
    "strip": "advanced_options_strip",
    "ignore": "advanced_options_ignore",
    "categories": "advanced_options_categories",
    "delay": "advanced_options_delay",
    "end_edit": "advanced_options_end_edit",
    "repeat": "advanced_options_repeat",
    "repeats": "advanced_options_repeats",
    "overlap": "advanced_options_overlap",
    "delete": "advanced_options_delete",
    "pin": "advanced_options_pin",
    "buttons": "advanced_options_buttons",
    "live_remind": "advanced_options_live_remind",
    "top_donations": "advanced_options_top_donations",
    "preview": "advanced_options_preview",
    "schedule_remind": "edit_schedule_reminder",
    "schedule_block_repeats": "advanced_options_schedule_block_repeats",
    "schedule_cancel": "advanced_options_schedule_cancel",
    "multistream": "advanced_options_multistream",
    "collab": "advanced_options_collab",
    # Extras-only main row (not in ALERT_SETTING_ORDER / edit menu).
    "silent": "advanced_options_silent",
}
