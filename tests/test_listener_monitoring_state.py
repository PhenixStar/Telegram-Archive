"""Blocked deletions and a silent listener are visible to monitoring.

The listener keeps its heartbeat, last update time, blocked-deletion count and
last rate-limit trip in the metadata table, where ``telegram-archive status``
reads them. None of it runs unless the listener does.
"""

import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from telethon import events

from src.listener import MassOperationProtector, TelegramListener
from tests.test_listener_extended import _make_config, _make_db, _make_listener_with_handlers

CHAT = -1001234567890


def _deletion(ids, chat_id=CHAT):
    event = MagicMock()
    event.chat_id = chat_id
    event.deleted_ids = ids
    return event


def _written(db) -> dict[str, str]:
    return {call.args[0]: call.args[1] for call in db.set_metadata.await_args_list}


class TestProtector:
    def test_trip_time_is_recorded(self):
        protector = MassOperationProtector(threshold=1, window_seconds=60)
        assert protector.last_trip_at is None
        protector.check_operation(CHAT, "deletion")
        protector.check_operation(CHAT, "deletion")
        assert protector.last_trip_at is not None and protector.last_trip_at.tzinfo is UTC

    def test_blocked_operations_count_against_the_chat(self):
        protector = MassOperationProtector(threshold=1, window_seconds=60)
        for _ in range(4):
            protector.check_operation(CHAT, "deletion")
        (_, blocked_count) = protector.get_blocked_chats()[CHAT]
        assert blocked_count == 3
        assert protector.stats["operations_blocked"] == 3


class TestBlockedDeletions:
    async def test_blocked_ids_are_counted_and_logged_once_per_event(self, caplog):
        listener, handlers, db, config = _make_listener_with_handlers(
            mass_operation_threshold=2, sync_deletions_edits=False
        )
        with caplog.at_level(logging.WARNING, logger="src.listener"):
            await handlers[events.MessageDeleted](_deletion([1, 2, 3, 4]))

        assert listener.stats["deletions_applied"] == 2
        assert listener.stats["deletions_blocked"] == 2
        blocked_lines = [r.getMessage() for r in caplog.records if "not applied" in r.getMessage()]
        assert len(blocked_lines) == 1
        assert "message ids: 3, 4" in blocked_lines[0]
        assert str(CHAT) not in blocked_lines[0]

    async def test_blocked_edits_do_not_count_as_blocked_deletions(self):
        listener, handlers, db, config = _make_listener_with_handlers(mass_operation_threshold=1)
        message = MagicMock(id=5, edit_date=None, message="t")
        event = MagicMock(chat_id=CHAT, message=message)
        for _ in range(3):
            await handlers[events.MessageEdited](event)
        assert listener._protector.stats["operations_blocked"] >= 1
        assert listener.stats["deletions_blocked"] == 0

    async def test_skipped_deletions_still_stamp_the_last_update(self):
        listener, handlers, db, config = _make_listener_with_handlers(listen_deletions=False)
        assert listener._last_update_at is None
        await handlers[events.MessageDeleted](_deletion([1]))
        assert listener._last_update_at is not None


class TestStateWrites:
    def _listener(self):
        db = _make_db()
        return TelegramListener(_make_config(), db), db

    async def test_heartbeat_always_written_other_values_only_on_change(self):
        listener, db = self._listener()
        listener._last_update_at = datetime(2026, 11, 23, 3, 0, tzinfo=UTC)

        await listener._write_listener_state(heartbeat=True)
        first = _written(db)
        assert set(first) == {"listener_heartbeat", "listener_last_update", "listener_deletions_blocked"}
        assert first["listener_deletions_blocked"] == "0"

        db.set_metadata.reset_mock()
        await listener._write_listener_state(heartbeat=True)
        assert set(_written(db)) == {"listener_heartbeat"}

        db.set_metadata.reset_mock()
        listener.stats["deletions_blocked"] = 3
        listener._protector.last_trip_at = datetime(2026, 11, 23, 3, 1, tzinfo=UTC)
        await listener._write_listener_state(heartbeat=False)
        assert _written(db) == {
            "listener_deletions_blocked": "3",
            "listener_last_rate_limit": "2026-11-23T03:01:00+00:00",
        }

    async def test_failed_write_is_retried_next_beat(self):
        listener, db = self._listener()
        db.set_metadata = AsyncMock(side_effect=RuntimeError("locked"))
        await listener._write_listener_state(heartbeat=False)  # must not raise
        assert listener._written_state == {}

        db.set_metadata = AsyncMock()
        await listener._write_listener_state(heartbeat=False)
        assert _written(db) == {"listener_deletions_blocked": "0"}

    async def test_run_resets_the_count_beats_and_writes_the_final_state(self, monkeypatch):
        monkeypatch.setattr("src.listener.LISTENER_HEARTBEAT_SECONDS", 0.01)
        listener, db = self._listener()

        async def run_briefly():
            listener.stats["deletions_blocked"] = 2
            await asyncio.sleep(0.05)

        listener.client = AsyncMock()
        listener.client.run_until_disconnected = AsyncMock(side_effect=run_briefly)

        await listener.run()

        keys = [call.args[0] for call in db.set_metadata.await_args_list]
        assert keys[:2] == ["listener_active_since", "listener_deletions_blocked"]
        assert db.set_metadata.await_args_list[1].args[1] == "0"
        assert keys.count("listener_heartbeat") >= 2
        assert ("listener_deletions_blocked", "2") in [c.args for c in db.set_metadata.await_args_list]
        assert keys[-1] == "listener_active_since"  # cleared last
        assert listener._heartbeat_task is None
