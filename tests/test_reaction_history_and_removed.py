"""Reactions taken back are kept, and every change of a count is recorded.

Port of upstream #519 (show reactions that were taken back; a partial
snapshot never marks one as taken back) and #533 (reaction_history), adapted
to the fork: one archive, no account_id, per-reactor rows kept.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Chat, Message, Reaction, ReactionHistory
from src.telegram_backup import TelegramBackup, _flag_reaction_snapshot, _reaction_rows

CHAT = -1001
MSG = 10


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'reactions.db'}")
    await manager.init()
    db = DatabaseAdapter(manager)
    async with manager.async_session_factory() as session:
        session.add(Chat(id=CHAT, type="channel", title="c"))
        for message_id in (MSG, MSG + 1):
            session.add(Message(id=message_id, chat_id=CHAT, date=datetime(2026, 1, 1), text="hi"))
        await session.commit()
    try:
        yield db
    finally:
        await manager.close()


def _rows(**counts):
    """{"thumbs": 3} style shorthand: one aggregate row per emoji."""
    names = {"thumbs": "👍", "heart": "❤️", "fire": "🔥"}
    return [{"emoji": names[name], "user_id": None, "count": count} for name, count in counts.items()]


async def _all(db, model):
    async with db.db_manager.async_session_factory() as session:
        return (await session.execute(select(model).order_by(model.id))).scalars().all()


class TestReconcile:
    async def test_a_message_that_is_not_archived_is_left_alone(self, adapter):
        assert await adapter.reconcile_reactions(999, CHAT, _rows(thumbs=1)) == "no_message"
        assert await _all(adapter, Reaction) == []

    async def test_first_snapshot_stores_rows_and_one_history_state(self, adapter):
        assert await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=3), source="backup") == "reconciled"
        assert await adapter.get_reactions(MSG, CHAT) == [{"emoji": "👍", "user_id": None, "count": 3}]
        history = (await adapter.get_reaction_history(CHAT, [MSG]))[MSG]
        assert [(h["count"], h["previous_count"], h["source"]) for h in history] == [(3, None, "backup")]

    async def test_the_same_snapshot_again_is_a_noop_and_keeps_first_seen(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=3))
        first_seen = (await _all(adapter, Reaction))[0].created_at
        assert await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=3)) == "noop"
        rows = await _all(adapter, Reaction)
        assert len(rows) == 1 and rows[0].created_at == first_seen
        assert len(await _all(adapter, ReactionHistory)) == 1

    async def test_an_emoji_absent_from_a_full_snapshot_is_kept_as_taken_back(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=3, heart=1))
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=3))
        assert await adapter.get_reactions(MSG, CHAT) == [{"emoji": "👍", "user_id": None, "count": 3}]
        stamped = [r for r in await _all(adapter, Reaction) if r.removed_at is not None]
        assert [(r.emoji, r.count) for r in stamped] == [("❤️", 1)]
        removed = (await adapter.get_removed_reactions(CHAT, [MSG]))[MSG]
        assert [(r["emoji"], r["count"], r["count_before"], r["back_at"]) for r in removed] == [("❤️", 1, 1, None)]

    async def test_an_empty_full_snapshot_takes_every_reaction_back(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=2))
        assert await adapter.reconcile_reactions(MSG, CHAT, []) == "reconciled"
        assert await adapter.get_reactions(MSG, CHAT) == []
        assert [r["emoji"] for r in (await adapter.get_removed_reactions(CHAT, [MSG]))[MSG]] == ["👍"]

    async def test_without_mark_removed_the_rows_are_deleted_but_history_keeps_the_drop(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=2))
        await adapter.reconcile_reactions(MSG, CHAT, [], mark_removed=False)
        assert await _all(adapter, Reaction) == []
        history = (await adapter.get_reaction_history(CHAT, [MSG]))[MSG]
        assert [(h["count"], h["previous_count"]) for h in history] == [(2, None), (0, 2)]

    async def test_a_partial_drop_and_a_return_are_both_kept(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=7))
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=5))
        removed = (await adapter.get_removed_reactions(CHAT, [MSG]))[MSG]
        assert [(r["count"], r["count_before"]) for r in removed] == [(2, 7)]
        await adapter.reconcile_reactions(MSG, CHAT, [])
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=1))
        history = (await adapter.get_reaction_history(CHAT, [MSG]))[MSG]
        assert [(h["count"], h["previous_count"]) for h in history] == [(7, None), (5, 7), (0, 5), (1, 0)]
        latest = (await adapter.get_removed_reactions(CHAT, [MSG]))[MSG][0]
        assert latest["count"] == 5 and latest["count_before"] == 5 and latest["back_at"] is not None
        # The returned emoji is live again with one row, no stamped leftovers.
        rows = await _all(adapter, Reaction)
        assert [(r.count, r.removed_at) for r in rows] == [(1, None)]

    async def test_per_reactor_rows_are_kept_and_summed_for_history(self, adapter):
        snapshot = _reaction_rows([{"emoji": "👍", "count": 3, "user_ids": [5, 6]}])
        assert snapshot == [
            {"emoji": "👍", "user_id": 5, "count": 1},
            {"emoji": "👍", "user_id": 6, "count": 1},
            {"emoji": "👍", "user_id": None, "count": 1},
        ]
        await adapter.reconcile_reactions(MSG, CHAT, snapshot)
        assert sorted(r["user_id"] or 0 for r in await adapter.get_reactions(MSG, CHAT)) == [0, 5, 6]
        # The same reactor named twice never collides on uq_reaction.
        await adapter.reconcile_reactions(MSG, CHAT, snapshot + [{"emoji": "👍", "user_id": 5, "count": 1}])
        assert (await adapter.get_reaction_history(CHAT, [MSG]))[MSG][-1]["count"] == 4

    async def test_a_reactor_who_took_back_and_gave_again_does_not_collide(self, adapter):
        rows = [{"emoji": "👍", "user_id": 5, "count": 1}]
        await adapter.reconcile_reactions(MSG, CHAT, rows)
        await adapter.reconcile_reactions(MSG, CHAT, [])
        assert await adapter.reconcile_reactions(MSG, CHAT, rows) == "reconciled"
        assert await adapter.get_reactions(MSG, CHAT) == [{"emoji": "👍", "user_id": 5, "count": 1}]

    async def test_rows_written_before_history_get_a_baseline_first(self, adapter):
        async with adapter.db_manager.async_session_factory() as session:
            session.add(
                Reaction(message_id=MSG, chat_id=CHAT, emoji="👍", count=4, created_at=datetime(2025, 5, 1))
            )
            await session.commit()
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=2), source="backup")
        history = (await adapter.get_reaction_history(CHAT, [MSG]))[MSG]
        assert [(h["count"], h["previous_count"], h["source"]) for h in history] == [
            (4, None, "baseline"),
            (2, 4, "backup"),
        ]
        assert history[0]["observed_at"] == datetime(2025, 5, 1)

    async def test_insert_reactions_keeps_its_api_and_never_hard_deletes(self, adapter):
        await adapter.insert_reactions(MSG, CHAT, _rows(thumbs=1, heart=1))
        await adapter.insert_reactions(MSG, CHAT, _rows(thumbs=1))
        await adapter.insert_reactions(MSG, CHAT, [])  # ignored, as before
        assert len(await _all(adapter, Reaction)) == 2
        assert [r["emoji"] for r in await adapter.get_reactions(MSG, CHAT)] == ["👍"]

    async def test_probe_finds_messages_with_any_row(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=1))
        await adapter.reconcile_reactions(MSG, CHAT, [])  # stamped rows still count
        assert await adapter.get_message_ids_with_reaction_rows(CHAT, [MSG, MSG + 1]) == {MSG}
        assert await adapter.get_message_ids_with_reaction_rows(CHAT, []) == set()

    async def test_deleting_the_chat_removes_reactions_and_their_history(self, adapter):
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=1))
        await adapter.delete_chat_and_related_data(CHAT)
        async with adapter.db_manager.async_session_factory() as session:
            assert (await session.execute(select(func.count()).select_from(ReactionHistory))).scalar_one() == 0
            assert (await session.execute(select(func.count()).select_from(Reaction))).scalar_one() == 0


class TestSnapshotFlags:
    def _message(self, results, *, min_flag=False):
        reactions = SimpleNamespace(results=results, min=min_flag)
        return SimpleNamespace(reactions=reactions)

    def test_a_whole_extraction_stays(self):
        data = {"reactions": [{"emoji": "👍", "count": 1, "user_ids": []}]}
        _flag_reaction_snapshot(self._message([object()]), data)
        assert data["reactions"] and data["_reactions_min"] is False

    def test_a_failed_extraction_becomes_none(self):
        data = {"reactions": []}
        _flag_reaction_snapshot(self._message([object(), object()]), data)
        assert data["reactions"] is None

    def test_a_partial_extraction_becomes_none(self):
        data = {"reactions": [{"emoji": "👍", "count": 1, "user_ids": []}]}
        _flag_reaction_snapshot(self._message([object(), object()]), data)
        assert data["reactions"] is None

    def test_no_reactions_is_an_empty_full_snapshot(self):
        data = {"reactions": []}
        _flag_reaction_snapshot(SimpleNamespace(reactions=None), data)
        assert data == {"reactions": [], "_reactions_min": False, "_reactions_full": True}

    def test_a_whole_snapshot_is_full_and_a_min_one_is_not(self):
        data = {"reactions": [{"emoji": "👍", "count": 1, "user_ids": []}]}
        _flag_reaction_snapshot(self._message([object()]), data)
        assert data["_reactions_full"] is True
        data = {"reactions": [{"emoji": "👍", "count": 1, "user_ids": []}]}
        _flag_reaction_snapshot(self._message([object()], min_flag=True), data)
        assert data["_reactions_full"] is False

    def test_a_failed_extraction_is_never_full(self):
        data = {"reactions": []}
        _flag_reaction_snapshot(self._message([object()]), data)
        assert (data["reactions"], data["_reactions_full"]) == (None, False)

    def test_a_message_without_the_reactions_field_reads_none(self):
        data = {"reactions": []}
        _flag_reaction_snapshot(SimpleNamespace(), data)
        assert (data["reactions"], data["_reactions_full"]) == (None, False)

    def test_a_min_payload_is_flagged(self):
        data = {"reactions": [{"emoji": "👍", "count": 1, "user_ids": []}]}
        _flag_reaction_snapshot(self._message([object()], min_flag=True), data)
        assert data["_reactions_min"] is True


class TestBackupSweep:
    def _backup(self, stored_ids):
        backup = TelegramBackup.__new__(TelegramBackup)
        backup.db = AsyncMock()
        backup.db.get_message_ids_with_reaction_rows.return_value = set(stored_ids)
        return backup

    async def test_empty_snapshot_reconciles_only_messages_with_rows(self):
        backup = self._backup({1})
        batch = [
            {"id": 1, "reactions": [], "_reactions_full": True},
            {"id": 2, "reactions": [], "_reactions_full": True},
        ]
        await backup._commit_batch(batch, CHAT)
        backup.db.get_message_ids_with_reaction_rows.assert_awaited_once_with(CHAT, [1, 2])
        backup.db.reconcile_reactions.assert_awaited_once_with(1, CHAT, [], mark_removed=True, source="backup")

    async def test_an_empty_snapshot_not_known_to_be_full_is_never_reconciled(self):
        backup = self._backup({1})
        await backup._commit_batch([{"id": 1, "reactions": []}, {"id": 2, "reactions": [], "_reactions_full": False}], CHAT)
        backup.db.reconcile_reactions.assert_not_awaited()
        backup.db.get_message_ids_with_reaction_rows.assert_not_awaited()

    async def test_a_full_read_with_no_reactions_takes_the_stored_ones_back(self, adapter):
        """End to end, as upstream: reactions None in a full read is an empty snapshot."""
        backup = TelegramBackup.__new__(TelegramBackup)
        backup.db = adapter
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=1))
        data = {"id": MSG, "reactions": []}
        _flag_reaction_snapshot(SimpleNamespace(reactions=None), data)

        await backup._reconcile_batch_reactions([data], CHAT)

        assert await adapter.get_reactions(MSG, CHAT) == []

    async def test_an_unflagged_empty_snapshot_leaves_stored_reactions_live(self, adapter):
        backup = TelegramBackup.__new__(TelegramBackup)
        backup.db = adapter
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=1))

        await backup._reconcile_batch_reactions([{"id": MSG, "reactions": []}], CHAT)

        assert {r["emoji"] for r in await adapter.get_reactions(MSG, CHAT)} == {"👍"}

    async def test_failed_extraction_is_never_reconciled(self):
        backup = self._backup(set())
        await backup._commit_batch([{"id": 1, "reactions": None}], CHAT)
        backup.db.reconcile_reactions.assert_not_awaited()
        backup.db.get_message_ids_with_reaction_rows.assert_not_awaited()

    async def test_a_min_snapshot_is_stored_only_where_no_rows_exist(self):
        backup = self._backup({1})
        snapshot = [{"emoji": "👍", "count": 2, "user_ids": []}]
        batch = [
            {"id": 1, "reactions": snapshot, "_reactions_min": True},
            {"id": 2, "reactions": snapshot, "_reactions_min": True},
            {"id": 3, "reactions": [], "_reactions_min": True},
        ]
        await backup._commit_batch(batch, CHAT)
        backup.db.reconcile_reactions.assert_awaited_once_with(
            2, CHAT, [{"emoji": "👍", "user_id": None, "count": 2}], mark_removed=True, source="backup"
        )

    async def test_a_min_snapshot_never_takes_back_a_stored_reaction(self, adapter):
        """End to end: the partial snapshot leaves the stored reaction live."""
        backup = TelegramBackup.__new__(TelegramBackup)
        backup.db = adapter
        await adapter.reconcile_reactions(MSG, CHAT, _rows(thumbs=1, heart=1))
        await backup._reconcile_batch_reactions(
            [{"id": MSG, "reactions": [{"emoji": "👍", "count": 1, "user_ids": []}], "_reactions_min": True}], CHAT
        )
        assert {r["emoji"] for r in await adapter.get_reactions(MSG, CHAT)} == {"👍", "❤️"}
