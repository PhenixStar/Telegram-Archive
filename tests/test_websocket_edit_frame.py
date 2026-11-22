"""A live edit frame carries formatting, the hidden-edit flag and a replaced file."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.web import dependencies as deps
from src.web import routes_websocket


@pytest.fixture
def manager(monkeypatch):
    mgr = MagicMock()
    mgr.broadcast_to_chat = AsyncMock()
    monkeypatch.setattr(deps, "manager", mgr)
    config = MagicMock()
    config.display_chat_ids = None
    monkeypatch.setattr(deps, "config", config)
    return mgr


async def test_edit_frame_passes_formatting_hide_flag_and_media(manager):
    await routes_websocket.handle_realtime_notification(
        {
            "type": "edit",
            "chat_id": 5,
            "data": {
                "message_id": 9,
                "new_text": "hi",
                "edit_date": "2026-11-23T00:00:00",
                "edit_hide": True,
                "entities": [{"type": "bold", "offset": 0, "length": 2}],
                "media": {"type": "photo", "file_path": "5/a.jpg"},
            },
        }
    )
    frame = manager.broadcast_to_chat.await_args.args[1]
    assert frame["edit_hide"] is True
    assert frame["entities"] == [{"type": "bold", "offset": 0, "length": 2}]
    assert frame["media"]["file_path"] == "5/a.jpg"


async def test_edit_frame_without_extras_keeps_its_old_shape(manager):
    await routes_websocket.handle_realtime_notification(
        {"type": "edit", "chat_id": 5, "data": {"message_id": 9, "new_text": "hi", "edit_date": None}}
    )
    frame = manager.broadcast_to_chat.await_args.args[1]
    assert set(frame) == {"type", "chat_id", "message_id", "new_text", "edit_date"}
