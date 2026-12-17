"""PTB PicklePersistence with secret scrubbing for wizard user_data.

Secrets stay in-memory for the live step; they must not land on the /data volume.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from telegram.ext import PersistenceInput, PicklePersistence

# Mid-wizard plaintext — never flush to disk (DB uses enc:v2 after finish).
USER_DATA_SECRET_KEYS = frozenset(
    {
        "discord_webhook",
        "webhook_url",
        "webhook_secret",
        "webhook_secret_plain",
        "gift_wiz_token",
        "pending_gift",
        "pending_share_token",
    }
)


def scrub_user_data(data: dict[Any, Any]) -> dict[Any, Any]:
    """Return a shallow copy of user_data without secret keys."""
    if not data:
        return data
    return {k: v for k, v in data.items() if k not in USER_DATA_SECRET_KEYS}


def persistence_filepath(database_path: Path) -> Path:
    return Path(database_path).resolve().parent / "ptb_persistence.pickle"


def build_persistence(database_path: Path) -> "ScrubbingPicklePersistence":
    return ScrubbingPicklePersistence(
        filepath=str(persistence_filepath(database_path)),
        store_data=PersistenceInput(
            bot_data=False,
            chat_data=True,
            user_data=True,
            callback_data=False,
        ),
        update_interval=10,
    )


def _may_write_persistence() -> bool:
    """Only the deploy leader may write the shared pickle (avoid dual-writer races)."""
    try:
        from config import is_job_leader

        return is_job_leader()
    except Exception:
        return True


class ScrubbingPicklePersistence(PicklePersistence):
    """PicklePersistence that drops USER_DATA_SECRET_KEYS before any write."""

    async def get_user_data(self) -> dict[int, dict]:
        data = await super().get_user_data()
        for uid, ud in list(data.items()):
            if isinstance(ud, dict):
                data[uid] = scrub_user_data(ud)
        return data

    async def update_user_data(self, user_id: int, data: dict) -> None:
        if not _may_write_persistence():
            return
        await super().update_user_data(user_id, scrub_user_data(dict(data)))

    async def update_chat_data(self, chat_id: int, data: dict) -> None:
        if not _may_write_persistence():
            return
        await super().update_chat_data(chat_id, data)

    async def update_conversation(
        self, name: str, key, new_state
    ) -> None:
        if not _may_write_persistence():
            return
        await super().update_conversation(name, key, new_state)

    async def flush(self) -> None:
        if not _may_write_persistence():
            return
        await super().flush()

    async def refresh_user_data(self, user_id: int, user_data: dict) -> None:
        # Drop secrets if an older pickle somehow still has them.
        for key in USER_DATA_SECRET_KEYS:
            user_data.pop(key, None)
        await super().refresh_user_data(user_id, user_data)
