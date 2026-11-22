"""A poll's later votes and a link preview's later card are kept as message snapshots."""

import json
from datetime import datetime

import pytest
from sqlalchemy import select

from src.db.adapter import DatabaseAdapter
from src.db.adapter_messages import _merge_poll_state
from src.db.base import DatabaseManager
from src.db.models import Message, MessageSnapshot

CHAT = -1003
SENT = datetime(2026, 11, 3, 9, 0)


def _poll(total: int, *, closed: bool = False, correct: bool | None = None) -> dict:
    return {
        "id": 77,
        "question": "Lunch?",
        "answers": [{"text": "Yes", "option": "AA=="}, {"text": "No", "option": "AQ=="}],
        "closed": closed,
        "public_voters": False,
        "multiple_choice": False,
        "quiz": False,
        "results": {"total_voters": total, "results": [{"option": "AA==", "voters": total, "correct": correct}]},
    }


PREVIEW = {"url": "https://example.com", "title": "Example"}


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'snapshots.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


async def _snapshots(adapter, message_id: int) -> list[MessageSnapshot]:
    async with adapter.db_manager.async_session_factory() as session:
        result = await session.execute(
            select(MessageSnapshot).where(MessageSnapshot.message_id == message_id).order_by(MessageSnapshot.id)
        )
        return list(result.scalars())


async def _raw(adapter, message_id: int) -> dict:
    async with adapter.db_manager.async_session_factory() as session:
        return json.loads((await session.get(Message, (message_id, CHAT))).raw_data)


async def _insert(adapter, message_id: int, raw_data: dict, **extra):
    await adapter.insert_message(
        {"id": message_id, "chat_id": CHAT, "date": SENT, "text": "", "raw_data": raw_data, **extra}
    )


async def test_a_changed_poll_adds_a_row_and_the_first_capture_stays(adapter):
    await _insert(adapter, 1, {"poll": _poll(1)})

    assert await adapter.record_message_snapshots(CHAT, 1, {"poll": _poll(1)}, source="sync") == []
    assert await adapter.record_message_snapshots(CHAT, 1, {"poll": _poll(3)}, source="sync") == ["poll"]
    assert await adapter.record_message_snapshots(CHAT, 1, {"poll": _poll(3)}, source="listener") == []

    [row] = await _snapshots(adapter, 1)
    assert (row.kind, row.source) == ("poll", "sync")
    assert json.loads(row.payload)["results"]["total_voters"] == 3
    assert (await _raw(adapter, 1))["poll"]["results"]["total_voters"] == 1


async def test_a_results_only_update_is_laid_over_the_kept_poll(adapter):
    await _insert(adapter, 2, {"poll": _poll(1, correct=True)})

    await adapter.record_message_snapshots(
        CHAT,
        2,
        {"poll": {"results": {"total_voters": 5, "results": [{"option": "AA==", "voters": 5, "correct": None}]}}},
        source="listener",
    )

    [row] = await _snapshots(adapter, 2)
    state = json.loads(row.payload)
    assert state["question"] == "Lunch?" and len(state["answers"]) == 2
    assert state["results"]["results"][0]["correct"] is True  # a quiz answer once known stays known


def test_merge_keeps_fields_a_read_leaves_out():
    merged = _merge_poll_state(_poll(1), {"closed": True, "question": None})
    assert merged["closed"] is True and merged["question"] == "Lunch?"


async def test_a_missing_first_capture_is_filled_without_a_row(adapter):
    await _insert(adapter, 3, {"grouped_id": "1"})

    assert await adapter.record_message_snapshots(CHAT, 3, {"preview": PREVIEW}, source="sync") == []

    assert (await _raw(adapter, 3))["webpage"] == PREVIEW
    assert await _snapshots(adapter, 3) == []


async def test_a_message_not_archived_returns_none(adapter):
    assert await adapter.record_message_snapshots(CHAT, 404, {"poll": _poll(1)}, source="sync") is None


async def test_a_backup_reread_keeps_the_first_preview_and_snapshots_the_new_one(adapter):
    await _insert(adapter, 4, {"webpage": PREVIEW, "entities": []})
    newer = {"url": "https://example.com", "title": "Example, renamed"}

    await _insert(adapter, 4, {"webpage": newer, "entities": []}, version_source="backup")

    assert (await _raw(adapter, 4))["webpage"] == PREVIEW
    [row] = await _snapshots(adapter, 4)
    assert (row.kind, json.loads(row.payload), row.source) == ("preview", newer, "backup")


async def test_an_import_reread_adds_no_snapshot(adapter):
    await _insert(adapter, 5, {"poll": _poll(1)})

    await _insert(adapter, 5, {"poll": _poll(9)}, version_source="import")

    assert await _snapshots(adapter, 5) == []
    assert (await _raw(adapter, 5))["poll"]["results"]["total_voters"] == 1


async def test_the_messages_page_carries_the_newest_state(adapter):
    await _insert(adapter, 6, {"poll": _poll(1)})
    await adapter.record_message_snapshots(CHAT, 6, {"poll": _poll(2)}, source="sync")
    await adapter.record_message_snapshots(CHAT, 6, {"poll": _poll(4, closed=True)}, source="listener")

    [message] = await adapter.get_messages_paginated(CHAT, limit=10)

    poll = message["snapshots"]["poll"]
    assert poll["count"] == 2
    assert poll["payload"]["results"]["total_voters"] == 4
    assert poll["source"] == "listener"
    assert poll["differs_from_first"] is True
    history = await adapter.get_message_snapshots(CHAT, 6)
    assert [state["payload"]["results"]["total_voters"] for state in history] == [2, 4]


async def test_find_poll_messages_matches_the_parsed_poll_id(adapter):
    await _insert(adapter, 7, {"poll": _poll(1)})
    await _insert(adapter, 8, {"poll": {**_poll(1), "id": 770}})

    assert await adapter.find_poll_messages(77) == [(CHAT, 7, None)]
    assert await adapter.find_poll_messages(12345) == []


async def test_deleting_a_message_deletes_its_snapshots(adapter):
    await _insert(adapter, 9, {"poll": _poll(1)})
    await adapter.record_message_snapshots(CHAT, 9, {"poll": _poll(2)}, source="sync")

    await adapter.delete_message(CHAT, 9)

    assert await _snapshots(adapter, 9) == []
