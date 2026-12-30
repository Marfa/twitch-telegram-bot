"""VK wall photo upload + attachments plumbing (mocked HTTP)."""

from __future__ import annotations

from unittest.mock import MagicMock

import vk_api


def check_vk_upload_wall_photo_attachment() -> None:
    calls: list[tuple] = []

    def fake_call(method, token, params=None, *, timeout=15):
        calls.append((method, params))
        if method == "photos.getWallUploadServer":
            return {"upload_url": "https://up.example/upload", "user_id": 1}
        if method == "photos.saveWallPhoto":
            assert params["group_id"] == 221536134
            assert params["server"] and params["photo"] and params["hash"]
            return [{"owner_id": -221536134, "id": 456}]
        raise AssertionError(method)

    orig_call = vk_api._call
    orig_upload = vk_api._upload_photo_file
    try:
        vk_api._call = fake_call
        vk_api._upload_photo_file = lambda url, data, fname, *, timeout: {
            "server": 1,
            "photo": "{}",
            "hash": "h",
        }
        att = vk_api.upload_wall_photo(
            "vk1.a.token", 221536134, b"\xff\xd8jpeg"
        )
    finally:
        vk_api._call = orig_call
        vk_api._upload_photo_file = orig_upload
    assert att == "photo-221536134_456"
    methods = [m for m, _ in calls]
    assert methods == ["photos.getWallUploadServer", "photos.saveWallPhoto"]


def check_vk_post_wall_attachments_param() -> None:
    sent: dict = {}

    def fake_call(method, token, params=None, *, timeout=15):
        sent.clear()
        sent.update(params or {})
        return {"post_id": 7}

    orig_call = vk_api._call
    try:
        vk_api._call = fake_call
        pid = vk_api.post_wall(
            "vk1.a.token", 221536134, "hello", attachments="photo-1_2"
        )
        assert pid == 7
        assert sent["attachments"] == "photo-1_2"
        assert sent["owner_id"] == -221536134
        assert sent["from_group"] == 1
        pid2 = vk_api.post_wall("vk1.a.token", 221536134, "plain")
        assert pid2 == 7
        assert "attachments" not in sent
    finally:
        vk_api._call = orig_call


def run() -> None:
    check_vk_upload_wall_photo_attachment()
    check_vk_post_wall_attachments_param()
