"""The rotating full deletion and edit pass, SYNC_DELETIONS_EDITS_OLDER_PER_RUN.

With SYNC_DELETIONS_EDITS_DAYS above 0 a run re-checks only recent messages.
The rotation re-checks older messages a budgeted slice per run, over the chats
whose last full pass is oldest, resuming each chat under a saved cursor.

The rotation runs on a real SQLite adapter, so its queries and the sync_status
bookkeeping are compiled and run. Telegram is a small fake that answers
``get_messages`` by id and records every request.
"""

import importlib.util
import logging
import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from telethon.errors import FloodWaitError

from src import telegram_backup
from src.config import Config, sync_deletions_edits_older_budget
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Base
from src.listener import TelegramListener
from src.message_utils import utcnow_naive
from src.telegram_backup import TelegramBackup

# Invented chats. Obviously fake ids, no titles.
CHAT_A = 641001
CHAT_B = 641002
CHAT_C = 641003
DAYS = 30.0
LOGGER = "src.telegram_backup"
MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261208_030_add_full_sync_rotation.py"


@pytest.fixture
async def real_adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'rotation.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


class FakeTelegram:
    """Answers ``get_messages(entity, ids=...)`` in order, None for a gone id."""

    def __init__(self, gone=(), fail_on_call=None, error=None):
        self.calls: list[tuple[object, list[int]]] = []
        self.gone = set(gone)
        self.fail_on_call = fail_on_call
        self.error = error

    async def get_messages(self, entity, ids):
        self.calls.append((entity, list(ids)))
        if self.fail_on_call == len(self.calls):
            raise self.error
        return [None if i in self.gone else SimpleNamespace(id=i, edit_date=None, reactions=None) for i in ids]

    def checked(self, entity=None) -> list[int]:
        return [i for e, ids in self.calls if entity is None or e == entity for i in ids]


class PoisonTelegram(FakeTelegram):
    """Fails every request that asks for ``poison``, the way a bug on one odd message would."""

    def __init__(self, poison):
        super().__init__()
        self.poison = poison

    async def get_messages(self, entity, ids):
        if self.poison in ids:
            self.calls.append((entity, list(ids)))
            raise RuntimeError("boom")
        return await super().get_messages(entity, ids)


def _backup(adapter, telegram, *, budget, days=DAYS, deletion_mode="soft"):
    backup = TelegramBackup.__new__(TelegramBackup)
    backup.config = SimpleNamespace(
        sync_deletions_edits=True,
        sync_deletions_edits_days=days,
        sync_deletions_edits_older_per_run=budget,
        deletion_mode=deletion_mode,
    )
    backup.db = adapter
    backup.client = telegram
    backup._keep_snapshots = AsyncMock()
    return backup


async def _seed(adapter, chat_id, *, older=(), recent=()):
    """A private chat with ``older`` ids posted 100 days ago and ``recent`` ids 1 day ago."""
    await adapter.upsert_chat({"id": chat_id, "type": "private", "first_name": "Sample"})
    now = utcnow_naive()
    rows = [{"id": i, "chat_id": chat_id, "date": now - timedelta(days=100), "text": "t"} for i in older]
    rows += [{"id": i, "chat_id": chat_id, "date": now - timedelta(days=1), "text": "t"} for i in recent]
    if rows:
        await adapter.insert_messages_batch(rows)


async def _state(adapter, chat_id):
    return (await adapter.get_full_sync_rotation()).get(chat_id, (None, None))


# --- The slice, the cursor and the budget ----------------------------------------


async def test_the_slice_reads_only_older_messages_newest_first(real_adapter):
    """The window is the per-chat pass's job; the rotation reads below it, highest id first."""
    await _seed(real_adapter, CHAT_A, older=range(1, 51), recent=range(51, 61))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync({CHAT_A: "entity-A"})

    assert telegram.checked() == list(range(50, 0, -1))
    assert [len(ids) for _, ids in telegram.calls] == [50]


async def test_a_large_chat_resumes_from_its_cursor_then_wraps(real_adapter):
    """250 older messages, 120 per run: two slices, a completing slice, then the top again."""
    await _seed(real_adapter, CHAT_A, older=range(1, 251))

    run1 = FakeTelegram()
    await _backup(real_adapter, run1, budget=120)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run1.checked() == list(range(250, 130, -1))
    assert [len(ids) for _, ids in run1.calls] == [100, 20]
    assert await _state(real_adapter, CHAT_A) == (131, None)

    run2 = FakeTelegram()
    await _backup(real_adapter, run2, budget=120)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run2.checked() == list(range(130, 10, -1))
    assert await _state(real_adapter, CHAT_A) == (11, None)

    run3 = FakeTelegram()
    await _backup(real_adapter, run3, budget=120)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run3.checked() == list(range(10, 0, -1))
    cursor, completed_at = await _state(real_adapter, CHAT_A)
    assert cursor is None
    assert completed_at is not None

    run4 = FakeTelegram()
    await _backup(real_adapter, run4, budget=120)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run4.checked() == list(range(250, 130, -1))


async def test_a_slice_that_ends_exactly_on_the_oldest_completes_next_run_for_free(real_adapter):
    await _seed(real_adapter, CHAT_A, older=range(1, 101))

    await _backup(real_adapter, FakeTelegram(), budget=100)._rotate_full_sync({CHAT_A: "entity-A"})
    assert await _state(real_adapter, CHAT_A) == (1, None)

    run2 = FakeTelegram()
    await _backup(real_adapter, run2, budget=100)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run2.calls == []
    cursor, completed_at = await _state(real_adapter, CHAT_A)
    assert cursor is None and completed_at is not None


async def test_the_budget_is_shared_across_chats(real_adapter):
    """80 + 80 older messages and a budget of 200: one request each, and both chats finish."""
    await _seed(real_adapter, CHAT_A, older=range(1, 81))
    await _seed(real_adapter, CHAT_B, older=range(1, 81))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=200)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert len(telegram.checked("entity-A")) == 80
    assert telegram.checked("entity-B") == list(range(80, 0, -1))
    assert (await _state(real_adapter, CHAT_A))[1] is not None
    assert (await _state(real_adapter, CHAT_B))[1] is not None


async def test_each_request_costs_a_full_batch_of_budget(real_adapter):
    """80 + 80 older messages and a budget of 120: the first chat's one request costs 100, the second gets 20."""
    await _seed(real_adapter, CHAT_A, older=range(1, 81))
    await _seed(real_adapter, CHAT_B, older=range(1, 81))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=120)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert len(telegram.checked("entity-A")) == 80
    assert telegram.checked("entity-B") == list(range(80, 60, -1))
    assert await _state(real_adapter, CHAT_B) == (61, None)


async def test_many_small_chats_make_no_more_requests_than_the_budget_allows(real_adapter):
    """Telegram limits requests, not ids: 30 chats of 3 older messages and a budget of 1000 make 10 requests."""
    chats = {CHAT_A + n: f"entity-{n}" for n in range(30)}
    for chat_id in chats:
        await _seed(real_adapter, chat_id, older=range(1, 4))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync(chats)

    assert len(telegram.calls) == 10
    state = await real_adapter.get_full_sync_rotation()
    assert sum(1 for chat_id in chats if state.get(chat_id, (None, None))[1] is not None) == 10


async def test_a_spent_budget_reads_no_further_chat(real_adapter):
    """Once the budget is used up, the chats left over wait for the next run without a database read."""
    for chat_id in (CHAT_A, CHAT_B, CHAT_C):
        await _seed(real_adapter, chat_id, older=range(1, 101))
    read_chats = []
    real_read = real_adapter.get_messages_sync_data

    async def counting_read(chat_id, **kwargs):
        read_chats.append(chat_id)
        return await real_read(chat_id, **kwargs)

    with patch.object(real_adapter, "get_messages_sync_data", side_effect=counting_read):
        await _backup(real_adapter, FakeTelegram(), budget=200)._rotate_full_sync(
            {CHAT_A: "entity-A", CHAT_B: "entity-B", CHAT_C: "entity-C"}
        )

    assert read_chats == [CHAT_A, CHAT_B]
    assert await _state(real_adapter, CHAT_C) == (None, None)


# --- Order -------------------------------------------------------------------------


async def test_the_chat_whose_last_pass_is_oldest_goes_first_never_completed_before_all(real_adapter):
    for chat_id in (CHAT_A, CHAT_B, CHAT_C):
        await _seed(real_adapter, chat_id, older=range(1, 11))
    now = utcnow_naive()
    await real_adapter.save_full_sync_progress(CHAT_A, cursor=None, completed_at=now - timedelta(days=3))
    await real_adapter.save_full_sync_progress(CHAT_C, cursor=None, completed_at=now - timedelta(days=9))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync(
        {CHAT_A: "entity-A", CHAT_B: "entity-B", CHAT_C: "entity-C"}
    )

    assert [entity for entity, _ in telegram.calls] == ["entity-B", "entity-C", "entity-A"]


async def test_a_chat_in_the_middle_of_a_pass_goes_before_one_that_has_not_started(real_adapter):
    """A chat added to the selection, with a lower id, must not push a half-checked chat back."""
    await _seed(real_adapter, CHAT_A, older=range(1, 301))
    await _seed(real_adapter, CHAT_B, older=range(1, 301))
    await real_adapter.save_full_sync_progress(CHAT_B, cursor=201)
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=100)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert telegram.checked() == list(range(200, 100, -1))
    assert [entity for entity, _ in telegram.calls] == ["entity-B"]


async def test_a_mid_pass_cursor_survives_while_the_completion_time_stays(real_adapter):
    """Saving a cursor must not clear the last completion, or the chat would jump the queue."""
    await _seed(real_adapter, CHAT_A, older=range(1, 301))
    earlier = utcnow_naive() - timedelta(days=5)
    await real_adapter.save_full_sync_progress(CHAT_A, cursor=None, completed_at=earlier)

    await _backup(real_adapter, FakeTelegram(), budget=100)._rotate_full_sync({CHAT_A: "entity-A"})

    cursor, completed_at = await _state(real_adapter, CHAT_A)
    assert cursor == 201
    assert completed_at == earlier


async def test_a_chat_with_no_older_messages_completes_without_a_request(real_adapter):
    await _seed(real_adapter, CHAT_A, recent=range(1, 6))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=50)._rotate_full_sync({CHAT_A: "entity-A"})

    assert telegram.calls == []
    assert (await _state(real_adapter, CHAT_A))[1] is not None


async def test_only_the_chats_handed_in_are_touched(real_adapter):
    """A chat outside this run's selection keeps its state and costs nothing."""
    await _seed(real_adapter, CHAT_A, older=range(1, 11))
    await _seed(real_adapter, CHAT_B, older=range(1, 11))
    telegram = FakeTelegram()

    await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync({CHAT_A: "entity-A"})

    assert {entity for entity, _ in telegram.calls} == {"entity-A"}
    assert await _state(real_adapter, CHAT_B) == (None, None)


# --- Failures ----------------------------------------------------------------------


async def test_a_flood_wait_keeps_the_cursor_and_ends_the_runs_rotation(real_adapter):
    await _seed(real_adapter, CHAT_A, older=range(1, 251))
    await _seed(real_adapter, CHAT_B, older=range(1, 11))
    flood = FloodWaitError(request=None, capture=telegram_backup.MAX_FLOOD_WAIT_SECONDS + 1)
    telegram = FakeTelegram(fail_on_call=2, error=flood)

    await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert await _state(real_adapter, CHAT_A) == (151, None)
    assert telegram.checked("entity-B") == []
    assert await _state(real_adapter, CHAT_B) == (None, None)

    resumed = FakeTelegram()
    await _backup(real_adapter, resumed, budget=1000)._rotate_full_sync({CHAT_A: "entity-A"})
    assert resumed.checked("entity-A")[0] == 150


@pytest.mark.parametrize("error", [ConnectionError("link down"), TimeoutError()])
async def test_a_lost_connection_stops_the_rotation_without_moving_the_cursor(real_adapter, error, caplog):
    """call_with_flood_retry does not retry a lost connection: skipping would mark unchecked messages as checked."""
    await _seed(real_adapter, CHAT_A, older=range(1, 251))
    await _seed(real_adapter, CHAT_B, older=range(1, 11))
    telegram = FakeTelegram(fail_on_call=2, error=error)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert await _state(real_adapter, CHAT_A) == (151, None)
    assert telegram.checked("entity-B") == []
    assert await _state(real_adapter, CHAT_B) == (None, None)
    assert "stopped early after a connection error" in caplog.text


async def test_a_dead_session_stops_the_rotation_without_moving_the_cursor(real_adapter, caplog):
    """An authorization error fails every later request too: skipping would mark unchecked messages as checked."""
    from telethon.errors import AuthKeyError

    await _seed(real_adapter, CHAT_A, older=range(1, 251))
    await _seed(real_adapter, CHAT_B, older=range(1, 11))
    telegram = FakeTelegram(fail_on_call=2, error=AuthKeyError(request=None, message="AUTH_KEY_UNREGISTERED"))

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert await _state(real_adapter, CHAT_A) == (151, None)
    assert telegram.checked("entity-B") == []
    assert "stopped early after an authorization error" in caplog.text


async def test_another_error_skips_the_batch_and_the_chat_carries_on(real_adapter):
    """Like the window pass: the failed batch is skipped, the rest of the chat is still checked."""
    await _seed(real_adapter, CHAT_A, older=range(1, 251))
    await _seed(real_adapter, CHAT_B, older=range(1, 11))
    telegram = FakeTelegram(fail_on_call=2, error=RuntimeError("boom"))

    await _backup(real_adapter, telegram, budget=1000)._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert telegram.checked("entity-A") == list(range(250, 0, -1))
    assert (await _state(real_adapter, CHAT_A))[1] is not None
    assert len(telegram.checked("entity-B")) == 10
    assert (await _state(real_adapter, CHAT_B))[1] is not None


async def test_a_batch_that_always_fails_does_not_stall_the_chat_across_runs(real_adapter):
    """A batch that fails on every run is passed over, so the pass reaches the chat's oldest message."""
    await _seed(real_adapter, CHAT_A, older=range(1, 501))

    run1 = PoisonTelegram(poison=350)
    await _backup(real_adapter, run1, budget=200)._rotate_full_sync({CHAT_A: "entity-A"})
    assert await _state(real_adapter, CHAT_A) == (301, None)

    run2 = PoisonTelegram(poison=350)
    await _backup(real_adapter, run2, budget=200)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run2.checked()[0] == 300
    assert await _state(real_adapter, CHAT_A) == (101, None)

    run3 = PoisonTelegram(poison=350)
    await _backup(real_adapter, run3, budget=200)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run3.checked() == list(range(100, 0, -1))
    assert (await _state(real_adapter, CHAT_A))[1] is not None

    # The next pass starts at the top and asks for the failed batch again.
    run4 = PoisonTelegram(poison=350)
    await _backup(real_adapter, run4, budget=200)._rotate_full_sync({CHAT_A: "entity-A"})
    assert 350 in run4.checked()


async def test_the_summary_counts_skipped_messages(real_adapter, caplog):
    await _seed(real_adapter, CHAT_A, older=range(1, 201))

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _backup(real_adapter, PoisonTelegram(poison=150), budget=1000)._rotate_full_sync({CHAT_A: "entity-A"})

    assert "re-checked 100 older messages in 1 chat(s)" in caplog.text
    assert "100 skipped after errors, re-checked next pass" in caplog.text


async def test_a_database_error_in_one_chat_keeps_its_progress_and_the_next_chat_runs(real_adapter):
    await _seed(real_adapter, CHAT_A, older=range(1, 251))
    await _seed(real_adapter, CHAT_B, older=range(1, 11))
    await real_adapter.save_full_sync_progress(CHAT_A, cursor=201)
    backup = _backup(real_adapter, FakeTelegram(), budget=1000)
    real_read = real_adapter.get_messages_sync_data

    async def failing_read(chat_id, **kwargs):
        if chat_id == CHAT_A:
            raise RuntimeError("database gone for this chat")
        return await real_read(chat_id, **kwargs)

    with patch.object(real_adapter, "get_messages_sync_data", side_effect=failing_read):
        await backup._rotate_full_sync({CHAT_A: "entity-A", CHAT_B: "entity-B"})

    assert await _state(real_adapter, CHAT_A) == (201, None)
    assert len(backup.client.checked("entity-B")) == 10
    assert (await _state(real_adapter, CHAT_B))[1] is not None


@pytest.mark.parametrize("deletion_mode", ["soft", "hard"])
async def test_a_message_deleted_at_the_cursor_does_not_stall_the_pass(real_adapter, deletion_mode):
    """The cursor is an id bound, not a row: the message under it may be gone next run."""
    await _seed(real_adapter, CHAT_A, older=range(1, 201))
    telegram = FakeTelegram(gone={101})

    await _backup(real_adapter, telegram, budget=100, deletion_mode=deletion_mode)._rotate_full_sync(
        {CHAT_A: "entity-A"}
    )
    assert await _state(real_adapter, CHAT_A) == (101, None)
    assert 101 not in await real_adapter.get_messages_sync_data(CHAT_A)

    run2 = FakeTelegram()
    await _backup(real_adapter, run2, budget=150)._rotate_full_sync({CHAT_A: "entity-A"})
    assert run2.checked() == list(range(100, 0, -1))
    assert (await _state(real_adapter, CHAT_A))[1] is not None


async def test_the_summary_counts_chats_without_naming_them(real_adapter, caplog):
    await _seed(real_adapter, CHAT_A, older=range(1, 11))
    await _seed(real_adapter, CHAT_B, older=range(1, 201))

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await _backup(real_adapter, FakeTelegram(gone={5}), budget=200)._rotate_full_sync(
            {CHAT_A: "entity-A", CHAT_B: "entity-B"}
        )

    assert (
        "Older-message rotation: re-checked 110 older messages in 2 chat(s), 1 deleted, 0 updated; "
        "1 chat(s) finished a pass, 1 of 2 have not finished one yet"
    ) in caplog.text
    assert str(CHAT_A) not in caplog.text and str(CHAT_B) not in caplog.text


# --- Adapter -----------------------------------------------------------------------


async def test_recording_a_completion_clears_the_cursor(real_adapter):
    """A finished pass starts the next one at the top, whatever cursor the caller hands in."""
    await _seed(real_adapter, CHAT_A, older=range(1, 11))
    await real_adapter.save_full_sync_progress(CHAT_A, cursor=5)

    await real_adapter.save_full_sync_progress(CHAT_A, cursor=3, completed_at=utcnow_naive())

    cursor, completed_at = await _state(real_adapter, CHAT_A)
    assert cursor is None
    assert completed_at is not None


async def test_a_chat_with_no_sync_status_row_gets_one_that_reads_like_none(real_adapter):
    """An imported chat may have messages and no sync_status row yet; the backup cursor stays at 0."""
    await _seed(real_adapter, CHAT_A, older=range(1, 151))

    await _backup(real_adapter, FakeTelegram(), budget=100)._rotate_full_sync({CHAT_A: "entity-A"})

    assert await _state(real_adapter, CHAT_A) == (51, None)
    assert await real_adapter.get_last_message_id(CHAT_A) == 0


async def test_progress_leaves_the_backup_counters_alone(real_adapter):
    await _seed(real_adapter, CHAT_A, older=range(1, 11))
    await real_adapter.update_sync_status(CHAT_A, 10, 10)

    await real_adapter.save_full_sync_progress(CHAT_A, cursor=5)
    await real_adapter.update_sync_status(CHAT_A, 12, 2)

    assert await real_adapter.get_last_message_id(CHAT_A) == 12
    assert await _state(real_adapter, CHAT_A) == (5, None)


async def test_a_capped_or_resumed_read_walks_down_from_the_newest_id(real_adapter):
    """A LIMIT or an id bound with no window still reads the newest ids first, never an arbitrary slice."""
    await _seed(real_adapter, CHAT_A, older=range(1, 11))

    assert list(await real_adapter.get_messages_sync_data(CHAT_A, limit=3)) == [10, 9, 8]
    assert list(await real_adapter.get_messages_sync_data(CHAT_A, below_id=5, limit=2)) == [4, 3]
    assert list(await real_adapter.get_messages_sync_data(CHAT_A, below_id=4)) == [3, 2, 1]


async def test_the_rotation_reads_unflagged_edits_of_its_slice_only(real_adapter):
    """The edit-flag lookup covers the slice in hand, not every unflagged edit of a large chat."""
    await _seed(real_adapter, CHAT_A)
    edited_at = utcnow_naive() - timedelta(days=99)
    old_date = utcnow_naive() - timedelta(days=100)
    rows = [{"id": i, "chat_id": CHAT_A, "date": old_date, "text": "t", "edit_date": edited_at} for i in range(1, 301)]
    await real_adapter.insert_messages_batch(rows)
    assert len(await real_adapter.get_unflagged_edit_ids(CHAT_A)) == 300
    assert await real_adapter.get_unflagged_edit_ids(CHAT_A, id_range=(201, 210)) == set(range(201, 211))

    lookups = []
    real_lookup = real_adapter.get_unflagged_edit_ids

    async def spying_lookup(chat_id, **kwargs):
        found = await real_lookup(chat_id, **kwargs)
        lookups.append(found)
        return found

    with patch.object(real_adapter, "get_unflagged_edit_ids", side_effect=spying_lookup):
        await _backup(real_adapter, FakeTelegram(), budget=100)._rotate_full_sync({CHAT_A: "entity-A"})

    assert lookups == [set(range(201, 301))]


# --- Off means today's behaviour ---------------------------------------------------


class TestTheBudget:
    ON = {"sync_deletions_edits": True, "sync_deletions_edits_days": 14.0, "sync_deletions_edits_older_per_run": 500}

    @pytest.mark.parametrize(
        ("override", "expected"),
        [
            ({}, 500),
            ({"sync_deletions_edits": False}, 0),
            ({"sync_deletions_edits_days": 0.0}, 0),
            ({"sync_deletions_edits_older_per_run": 0}, 0),
            ({"sync_deletions_edits_older_per_run": -5}, 0),
            ({"sync_deletions_edits_older_per_run": True}, 0),
        ],
    )
    def test_it_is_zero_unless_sync_is_on_with_a_window(self, override, expected):
        assert sync_deletions_edits_older_budget(SimpleNamespace(**{**self.ON, **override})) == expected

    def test_a_mock_config_reads_as_off(self):
        assert sync_deletions_edits_older_budget(MagicMock()) == 0
        config = MagicMock()
        config.sync_deletions_edits = True
        config.sync_deletions_edits_days = 14.0
        assert sync_deletions_edits_older_budget(config) == 0

    @pytest.mark.parametrize(("budget", "days", "sync"), [(0, 14.0, True), (500, 0.0, True), (500, 14.0, False)])
    async def test_off_makes_no_database_or_telegram_call(self, budget, days, sync):
        backup = TelegramBackup.__new__(TelegramBackup)
        backup.config = SimpleNamespace(
            sync_deletions_edits=sync, sync_deletions_edits_days=days, sync_deletions_edits_older_per_run=budget
        )
        backup.db = AsyncMock()
        backup.client = AsyncMock()
        await backup._rotate_full_sync({CHAT_A: "entity-A"})
        assert backup.db.mock_calls == []
        assert backup.client.mock_calls == []


class TestTheSetting:
    def _config(self, tmp_path, **env):
        base = {"CHAT_TYPES": "private", "BACKUP_PATH": str(tmp_path), "DATABASE_DIR": str(tmp_path), **env}
        with patch.dict(os.environ, base, clear=True):
            return Config()

    def test_unset_is_off(self, tmp_path):
        assert self._config(tmp_path).sync_deletions_edits_older_per_run == 0

    def test_parses_a_count(self, tmp_path):
        config = self._config(tmp_path, SYNC_DELETIONS_EDITS_OLDER_PER_RUN="20000")
        assert config.sync_deletions_edits_older_per_run == 20000

    def test_negative_floored_and_empty_is_default(self, tmp_path):
        assert self._config(tmp_path, SYNC_DELETIONS_EDITS_OLDER_PER_RUN="-5").sync_deletions_edits_older_per_run == 0
        assert self._config(tmp_path, SYNC_DELETIONS_EDITS_OLDER_PER_RUN="").sync_deletions_edits_older_per_run == 0

    def test_non_integer_stops_startup(self, tmp_path):
        with pytest.raises(ValueError):
            self._config(tmp_path, SYNC_DELETIONS_EDITS_OLDER_PER_RUN="lots")

    def test_banner_names_the_rotation_only_when_it_runs(self, tmp_path, caplog):
        config = self._config(
            tmp_path,
            SYNC_DELETIONS_EDITS="true",
            SYNC_DELETIONS_EDITS_DAYS="14",
            SYNC_DELETIONS_EDITS_OLDER_PER_RUN="20000",
        )
        with caplog.at_level(logging.WARNING, logger="src.config"):
            config.log_summary()
        assert "SYNC_DELETIONS_EDITS_OLDER_PER_RUN=20000" in caplog.text

        caplog.clear()
        config = self._config(tmp_path, SYNC_DELETIONS_EDITS="true", SYNC_DELETIONS_EDITS_OLDER_PER_RUN="20000")
        with caplog.at_level(logging.WARNING, logger="src.config"):
            config.log_summary()
        assert "SYNC_DELETIONS_EDITS_OLDER_PER_RUN" not in caplog.text


def test_the_listener_names_the_rotation_when_it_reaches_older_posts(caplog):
    listener = TelegramListener.__new__(TelegramListener)
    listener.config = SimpleNamespace(
        sync_deletions_edits=True, sync_deletions_edits_days=14.0, sync_deletions_edits_older_per_run=20000
    )
    with caplog.at_level(logging.WARNING, logger="src.listener"):
        listener._log_blocked_deletions([1, 2])
    assert "records those posted in the last 14 days" in caplog.text
    assert "older ones when the rotation (SYNC_DELETIONS_EDITS_OLDER_PER_RUN) reaches them" in caplog.text
    assert "SYNC_DELETIONS_EDITS_DAYS=0" not in caplog.text


# --- Which chats a run hands in ------------------------------------------------------


class _Ent:
    def __init__(self, mid):
        self.mid = mid


def _rotation_backup():
    backup = TelegramBackup.__new__(TelegramBackup)
    backup._get_marked_id = MagicMock(side_effect=lambda e: e.mid)
    return backup


def test_backed_up_and_early_stop_unreached_chats_take_part_failed_ones_do_not():
    dialogs = [SimpleNamespace(entity=_Ent(mid)) for mid in (1, 2, 3, 4, 5)]
    # 1 backed up, 2 failed this run, 3 smart-skipped (backed up), 4 and 5 past an
    # early stop; 5 has never been stored, so it has no sync_status row.
    entities = _rotation_backup()._older_rotation_entities(
        dialogs, backed_up_chat_ids={1, 3}, reached_chat_ids={1, 2, 3}, sync_map={1: 9, 2: 9, 3: 9, 4: 9}
    )
    assert list(entities) == [1, 3, 4]
    assert entities[4] is dialogs[3].entity


# --- Migration ---------------------------------------------------------------------


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_030", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(conn):
    return {c["name"] for c in sa.inspect(conn).get_columns("sync_status")}


def test_migration_adds_and_removes_the_columns_idempotently(tmp_path):
    migration = _load_migration()
    assert migration.revision == "030" and migration.down_revision == "029"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE sync_status (chat_id BIGINT PRIMARY KEY, last_message_id BIGINT, message_count INTEGER)"
            )
        )
        conn.execute(sa.text("INSERT INTO sync_status VALUES (201, 77, 5)"))

    def run(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    for _ in range(2):  # a re-run changes nothing
        run(migration.upgrade)
        with engine.connect() as conn:
            assert {"full_sync_cursor", "full_sync_completed_at"} <= _columns(conn)
            row = conn.execute(
                sa.text(
                    "SELECT last_message_id, message_count, full_sync_cursor, full_sync_completed_at FROM sync_status"
                )
            ).one()
            # A row from before the columns reads as never having finished a pass.
            assert tuple(row) == (77, 5, None, None)
    for _ in range(2):
        run(migration.downgrade)
        with engine.connect() as conn:
            assert not {"full_sync_cursor", "full_sync_completed_at"} & _columns(conn)
            assert tuple(conn.execute(sa.text("SELECT last_message_id, message_count FROM sync_status")).one()) == (
                77,
                5,
            )
    engine.dispose()


def test_migration_is_a_no_op_on_a_create_all_schema_and_without_the_table():
    migration = _load_migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            migration.downgrade()
        assert sa.inspect(conn).get_table_names() == []
        Base.metadata.create_all(conn)
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        assert {"full_sync_cursor", "full_sync_completed_at"} <= _columns(conn)


# --- Wiring in backup_all ----------------------------------------------------------


class TestBackupAllHandsInTheRunsChats:
    """The rotation sees the chats this run backed up, regular and archived, and only when on."""

    def _backup(self, budget):
        from telethon.errors import ChannelPrivateError

        from tests.test_group_migration import _Ent as SweepEnt
        from tests.test_group_migration import _make_sweep_backup

        ok, forbidden, archived_dialog = (
            SimpleNamespace(entity=SweepEnt(mid), date=None, message=None) for mid in (10, 11, 12)
        )
        backup = _make_sweep_backup(
            followed=set(), whitelist_mode=True, chat_ids={10, 11, 12}, main_dialogs=[ok, forbidden]
        )
        backup._get_dialogs = AsyncMock(
            side_effect=lambda archived=False: [archived_dialog] if archived else [ok, forbidden]
        )
        backup.config.sync_deletions_edits = True
        backup.config.sync_deletions_edits_days = 14.0
        backup.config.sync_deletions_edits_older_per_run = budget

        async def backup_dialog(dialog, is_archived=False):
            if dialog is forbidden:
                raise ChannelPrivateError(request=None)
            return 0

        backup._backup_dialog = AsyncMock(side_effect=backup_dialog)
        backup._rotate_full_sync = AsyncMock()
        return backup, ok, archived_dialog

    async def test_a_failed_chat_is_left_out_and_an_archived_one_is_in(self):
        backup, ok, archived = self._backup(500)

        await backup.backup_all()

        backup._rotate_full_sync.assert_awaited_once()
        assert backup._rotate_full_sync.await_args.args[0] == {10: ok.entity, 12: archived.entity}

    async def test_a_failed_archived_chat_with_a_sync_row_stays_out(self):
        """A chat that raised this run, regular or archived, is never handed in, even with a sync_status row."""
        backup, ok, archived_dialog = self._backup(500)
        backup.db.get_all_last_message_ids = AsyncMock(return_value={10: 5, 11: 5, 12: 5})
        # Each dialog has news, so none is smart-skipped: every one is really backed up.
        for dialog in (*backup._get_dialogs.side_effect(), archived_dialog):
            dialog.message = SimpleNamespace(id=99)

        async def backup_dialog(dialog, is_archived=False):
            if dialog is not ok:
                raise RuntimeError("boom")
            return 0

        backup._backup_dialog = AsyncMock(side_effect=backup_dialog)

        await backup.backup_all()

        assert backup._rotate_full_sync.await_args.args[0] == {10: ok.entity}

    async def test_off_never_calls_the_rotation(self):
        backup, _, _ = self._backup(0)

        await backup.backup_all()

        backup._rotate_full_sync.assert_not_awaited()
        backup._backup_folders.assert_awaited_once()

    async def test_a_rotation_failure_does_not_abort_the_run(self):
        backup, _, _ = self._backup(500)
        backup._rotate_full_sync = AsyncMock(side_effect=RuntimeError("boom"))

        await backup.backup_all()

        backup._backup_folders.assert_awaited_once()
