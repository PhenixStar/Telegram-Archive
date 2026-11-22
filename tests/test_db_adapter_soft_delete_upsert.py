import asyncio
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Message, MessageVersion


@pytest.fixture
async def sqlite_adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'telegram_archive.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


async def _get_message(adapter: DatabaseAdapter, message_id: int, chat_id: int) -> Message:
    async with adapter.db_manager.async_session_factory() as session:
        message = await session.get(Message, (message_id, chat_id))
        assert message is not None
        return message


async def _get_versions(adapter: DatabaseAdapter, message_id: int, chat_id: int) -> list[MessageVersion]:
    async with adapter.db_manager.async_session_factory() as session:
        result = await session.execute(
            select(MessageVersion)
            .where(MessageVersion.message_id == message_id, MessageVersion.chat_id == chat_id)
            .order_by(MessageVersion.id.asc())
        )
        return list(result.scalars())


@pytest.mark.asyncio
async def test_insert_message_upsert_preserves_soft_delete_marker(sqlite_adapter):
    deleted_at = datetime(2026, 6, 25, 10, 30)

    await sqlite_adapter.insert_message(
        {
            "id": 1,
            "chat_id": 100,
            "date": datetime(2026, 6, 25, 10, 0),
            "text": "original",
        }
    )
    await sqlite_adapter.mark_message_deleted(100, 1, deleted_at)

    await sqlite_adapter.insert_message(
        {
            "id": 1,
            "chat_id": 100,
            "date": datetime(2026, 6, 25, 10, 0),
            "text": "reprocessed",
        }
    )

    message = await _get_message(sqlite_adapter, 1, 100)
    # Re-processing without edit evidence (no edit_date) must NOT overwrite
    # archived text — upserts only replace text with a newer/equal edit_date.
    assert message.text == "original"
    assert message.is_deleted == 1
    assert message.deleted_at == deleted_at


@pytest.mark.asyncio
async def test_insert_messages_batch_upsert_preserves_soft_delete_marker(sqlite_adapter):
    deleted_at = datetime(2026, 6, 25, 11, 30)

    await sqlite_adapter.insert_messages_batch(
        [
            {
                "id": 2,
                "chat_id": 100,
                "date": datetime(2026, 6, 25, 11, 0),
                "text": "original",
            }
        ]
    )
    await sqlite_adapter.mark_message_deleted(100, 2, deleted_at)

    await sqlite_adapter.insert_messages_batch(
        [
            {
                "id": 2,
                "chat_id": 100,
                "date": datetime(2026, 6, 25, 11, 0),
                "text": "reprocessed",
            }
        ]
    )

    message = await _get_message(sqlite_adapter, 2, 100)
    # Same invariant as above for the batch path: no edit evidence, no overwrite.
    assert message.text == "original"
    assert message.is_deleted == 1
    assert message.deleted_at == deleted_at


@pytest.mark.asyncio
async def test_fresh_insert_not_marked_deleted(sqlite_adapter):
    """A brand-new message inserts as not-deleted with a null deleted_at."""
    await sqlite_adapter.insert_message(
        {"id": 3, "chat_id": 100, "date": datetime(2026, 6, 25, 12, 0), "text": "hello"}
    )

    message = await _get_message(sqlite_adapter, 3, 100)
    assert message.is_deleted == 0
    assert message.deleted_at is None


@pytest.mark.asyncio
async def test_upsert_with_is_deleted_and_timestamp_sets_marker(sqlite_adapter):
    """An upsert whose payload carries is_deleted + deleted_at sets both on conflict."""
    deleted_at = datetime(2026, 6, 25, 13, 30)

    await sqlite_adapter.insert_message(
        {"id": 4, "chat_id": 100, "date": datetime(2026, 6, 25, 13, 0), "text": "original"}
    )
    await sqlite_adapter.insert_message(
        {
            "id": 4,
            "chat_id": 100,
            "date": datetime(2026, 6, 25, 13, 0),
            "text": "now deleted",
            "is_deleted": 1,
            "deleted_at": deleted_at,
        }
    )

    message = await _get_message(sqlite_adapter, 4, 100)
    assert message.is_deleted == 1
    assert message.deleted_at == deleted_at


@pytest.mark.asyncio
async def test_upsert_with_is_deleted_no_timestamp_preserves_existing(sqlite_adapter):
    """An upsert with is_deleted=1 but no deleted_at keeps the existing timestamp."""
    first_deleted_at = datetime(2026, 6, 25, 14, 30)

    await sqlite_adapter.insert_message(
        {"id": 5, "chat_id": 100, "date": datetime(2026, 6, 25, 14, 0), "text": "original"}
    )
    await sqlite_adapter.mark_message_deleted(100, 5, first_deleted_at)
    await sqlite_adapter.insert_message(
        {
            "id": 5,
            "chat_id": 100,
            "date": datetime(2026, 6, 25, 14, 0),
            "text": "reprocessed",
            "is_deleted": 1,
        }
    )

    message = await _get_message(sqlite_adapter, 5, 100)
    assert message.is_deleted == 1
    assert message.deleted_at == first_deleted_at


@pytest.mark.asyncio
async def test_mark_message_deleted_twice_keeps_first_timestamp(sqlite_adapter):
    """Re-marking a soft-deleted message preserves the original deletion time (coalesce)."""
    first = datetime(2026, 6, 25, 15, 0)
    second = datetime(2026, 6, 25, 16, 0)

    await sqlite_adapter.insert_message(
        {"id": 6, "chat_id": 100, "date": datetime(2026, 6, 25, 14, 0), "text": "original"}
    )
    await sqlite_adapter.mark_message_deleted(100, 6, first)
    await sqlite_adapter.mark_message_deleted(100, 6, second)

    message = await _get_message(sqlite_adapter, 6, 100)
    assert message.is_deleted == 1
    assert message.deleted_at == first


@pytest.mark.asyncio
async def test_mark_message_deleted_defaults_timestamp_when_none(sqlite_adapter):
    """Omitting deleted_at falls back to a server-generated timestamp."""
    await sqlite_adapter.insert_message(
        {"id": 7, "chat_id": 100, "date": datetime(2026, 6, 25, 14, 0), "text": "original"}
    )
    await sqlite_adapter.mark_message_deleted(100, 7)

    message = await _get_message(sqlite_adapter, 7, 100)
    assert message.is_deleted == 1
    assert message.deleted_at is not None


@pytest.mark.asyncio
async def test_get_messages_sync_data_excludes_soft_deleted(sqlite_adapter):
    """Soft-deleted rows are excluded from the sync set so they aren't re-checked."""
    await sqlite_adapter.insert_message(
        {"id": 10, "chat_id": 200, "date": datetime(2026, 6, 25, 17, 0), "text": "live"}
    )
    await sqlite_adapter.insert_message(
        {"id": 11, "chat_id": 200, "date": datetime(2026, 6, 25, 17, 1), "text": "to delete"}
    )
    await sqlite_adapter.mark_message_deleted(200, 11)

    sync_data = await sqlite_adapter.get_messages_sync_data(200)
    assert set(sync_data.keys()) == {10}


@pytest.mark.asyncio
async def test_update_message_text_records_previous_version(sqlite_adapter):
    await sqlite_adapter.insert_message(
        {"id": 20, "chat_id": 300, "date": datetime(2026, 6, 26, 9, 0), "text": "original"}
    )

    edit_date = datetime(2026, 6, 26, 9, 5)
    await sqlite_adapter.update_message_text(300, 20, "edited", edit_date)

    message = await _get_message(sqlite_adapter, 20, 300)
    versions = await _get_versions(sqlite_adapter, 20, 300)
    assert message.text == "edited"
    assert message.edit_date == edit_date
    assert len(versions) == 1
    assert versions[0].text == "original"
    assert versions[0].date == datetime(2026, 6, 26, 9, 0)


@pytest.mark.asyncio
async def test_update_message_text_is_idempotent(sqlite_adapter):
    edit_date = datetime(2026, 6, 26, 10, 5)
    await sqlite_adapter.insert_message(
        {"id": 21, "chat_id": 300, "date": datetime(2026, 6, 26, 10, 0), "text": "original"}
    )

    await sqlite_adapter.update_message_text(300, 21, "edited", edit_date)
    await sqlite_adapter.update_message_text(300, 21, "edited", edit_date)

    versions = await _get_versions(sqlite_adapter, 21, 300)
    assert len(versions) == 1
    assert versions[0].text == "original"


@pytest.mark.asyncio
async def test_update_message_text_same_text_is_not_an_edit(sqlite_adapter):
    """Telegram moves edit_date for a reaction-only change: same text and formatting is no edit."""
    await sqlite_adapter.insert_message(
        {"id": 28, "chat_id": 300, "date": datetime(2026, 6, 26, 10, 0), "text": "original"}
    )

    reaction_edit_date = datetime(2026, 6, 26, 10, 15)
    outcome = await sqlite_adapter.update_message_text(300, 28, "original", reaction_edit_date)

    message = await _get_message(sqlite_adapter, 28, 300)
    versions = await _get_versions(sqlite_adapter, 28, 300)
    assert outcome == "noop"
    assert message.text == "original"
    assert message.edit_date is None
    assert versions == []


@pytest.mark.asyncio
async def test_update_message_text_older_edit_date_does_not_roll_back(sqlite_adapter):
    current_edit_date = datetime(2026, 6, 26, 10, 30)
    old_edit_date = datetime(2026, 6, 26, 10, 10)
    await sqlite_adapter.insert_message(
        {
            "id": 27,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 10, 0),
            "text": "current",
            "edit_date": current_edit_date,
        }
    )

    await sqlite_adapter.update_message_text(300, 27, "older", old_edit_date)

    message = await _get_message(sqlite_adapter, 27, 300)
    versions = await _get_versions(sqlite_adapter, 27, 300)
    assert message.text == "current"
    assert message.edit_date == current_edit_date
    assert versions == []


@pytest.mark.asyncio
async def test_text_only_edit_records_previous_version(sqlite_adapter):
    await sqlite_adapter.insert_message(
        {"id": 22, "chat_id": 300, "date": datetime(2026, 6, 26, 11, 0), "text": "caption"}
    )

    await sqlite_adapter.update_message_text(300, 22, "caption edited", None)

    message = await _get_message(sqlite_adapter, 22, 300)
    versions = await _get_versions(sqlite_adapter, 22, 300)
    assert message.text == "caption edited"
    assert message.edit_date is None
    assert len(versions) == 1
    assert versions[0].text == "caption"
    assert versions[0].date == datetime(2026, 6, 26, 11, 0)


@pytest.mark.asyncio
async def test_upsert_with_newer_edit_date_records_previous_version(sqlite_adapter):
    await sqlite_adapter.insert_message(
        {"id": 23, "chat_id": 300, "date": datetime(2026, 6, 26, 12, 0), "text": "original"}
    )
    edit_date = datetime(2026, 6, 26, 12, 30)

    await sqlite_adapter.insert_message(
        {
            "id": 23,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "edited via backup",
            "edit_date": edit_date,
        },
    )

    message = await _get_message(sqlite_adapter, 23, 300)
    versions = await _get_versions(sqlite_adapter, 23, 300)
    assert message.text == "edited via backup"
    assert message.edit_date == edit_date
    assert len(versions) == 1
    assert versions[0].text == "original"
    assert versions[0].date == datetime(2026, 6, 26, 12, 0)


@pytest.mark.asyncio
async def test_upsert_with_same_edit_date_records_previous_version(sqlite_adapter):
    edit_date = datetime(2026, 6, 26, 12, 30)
    await sqlite_adapter.insert_message(
        {
            "id": 33,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "original",
            "edit_date": edit_date,
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 33,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "edited via backup",
            "edit_date": edit_date,
        },
    )

    message = await _get_message(sqlite_adapter, 33, 300)
    versions = await _get_versions(sqlite_adapter, 33, 300)
    assert message.text == "edited via backup"
    assert message.edit_date == edit_date
    assert len(versions) == 1
    assert versions[0].text == "original"
    assert versions[0].date == edit_date


@pytest.mark.asyncio
async def test_upsert_with_same_aware_edit_date_records_previous_version(sqlite_adapter):
    edit_date = datetime(2026, 6, 26, 12, 30)
    aware_edit_date = datetime(2026, 6, 26, 12, 30, tzinfo=UTC)
    await sqlite_adapter.insert_message(
        {
            "id": 34,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "original",
            "edit_date": edit_date,
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 34,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "edited via backup",
            "edit_date": aware_edit_date,
        },
    )

    message = await _get_message(sqlite_adapter, 34, 300)
    versions = await _get_versions(sqlite_adapter, 34, 300)
    assert message.text == "edited via backup"
    assert message.edit_date == edit_date
    assert len(versions) == 1
    assert versions[0].text == "original"
    assert versions[0].date == edit_date


@pytest.mark.asyncio
async def test_repeated_upsert_with_same_edit_date_is_idempotent(sqlite_adapter):
    edit_date = datetime(2026, 6, 26, 12, 30)
    edited_message = {
        "id": 35,
        "chat_id": 300,
        "date": datetime(2026, 6, 26, 12, 0),
        "text": "edited via backup",
        "edit_date": edit_date,
    }
    await sqlite_adapter.insert_message(
        {
            "id": 35,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "original",
            "edit_date": edit_date,
        }
    )

    await sqlite_adapter.insert_message(edited_message)
    await sqlite_adapter.insert_message(edited_message)

    message = await _get_message(sqlite_adapter, 35, 300)
    versions = await _get_versions(sqlite_adapter, 35, 300)
    assert message.text == "edited via backup"
    assert message.edit_date == edit_date
    assert len(versions) == 1
    assert versions[0].text == "original"
    assert versions[0].date == edit_date


@pytest.mark.asyncio
async def test_upsert_same_text_never_bumps_edit_date(sqlite_adapter):
    """A re-scan whose only change is a reaction-moved edit_date is no edit (no phantom pencil)."""
    await sqlite_adapter.insert_message(
        {"id": 29, "chat_id": 300, "date": datetime(2026, 6, 26, 12, 0), "text": "original"}
    )
    reaction_edit_date = datetime(2026, 6, 26, 12, 30)

    await sqlite_adapter.insert_message(
        {
            "id": 29,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 12, 0),
            "text": "original",
            "edit_date": reaction_edit_date,
        },
    )

    message = await _get_message(sqlite_adapter, 29, 300)
    versions = await _get_versions(sqlite_adapter, 29, 300)
    assert message.text == "original"
    assert message.edit_date is None
    assert versions == []


@pytest.mark.asyncio
async def test_upsert_with_older_edit_date_does_not_roll_back(sqlite_adapter):
    current_edit_date = datetime(2026, 6, 26, 13, 30)
    old_edit_date = datetime(2026, 6, 26, 13, 5)
    await sqlite_adapter.insert_message(
        {
            "id": 24,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 13, 0),
            "text": "current text",
            "edit_date": current_edit_date,
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 24,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 13, 0),
            "text": "old import text",
            "edit_date": old_edit_date,
        },
    )

    message = await _get_message(sqlite_adapter, 24, 300)
    versions = await _get_versions(sqlite_adapter, 24, 300)
    assert message.text == "current text"
    assert message.edit_date == current_edit_date
    assert versions == []


@pytest.mark.asyncio
async def test_concurrent_upserts_keep_newest_edit_date(sqlite_adapter):
    await sqlite_adapter.insert_message(
        {"id": 32, "chat_id": 300, "date": datetime(2026, 6, 26, 15, 0), "text": "original"}
    )

    async def upsert(text: str, edit_date: datetime) -> None:
        await sqlite_adapter.insert_message(
            {
                "id": 32,
                "chat_id": 300,
                "date": datetime(2026, 6, 26, 15, 0),
                "text": text,
                "edit_date": edit_date,
            },
        )

    newer = datetime(2026, 6, 26, 15, 30)
    older = datetime(2026, 6, 26, 15, 10)
    await asyncio.gather(upsert("newer", newer), upsert("older", older))

    message = await _get_message(sqlite_adapter, 32, 300)
    assert message.text == "newer"
    assert message.edit_date == newer


@pytest.mark.asyncio
async def test_upsert_filling_empty_text_preserves_existing_edit_date(sqlite_adapter):
    current_edit_date = datetime(2026, 6, 26, 13, 45)
    await sqlite_adapter.insert_message(
        {
            "id": 26,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 13, 40),
            "text": "",
            "edit_date": current_edit_date,
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 26,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 13, 40),
            "text": "filled text",
        },
    )

    message = await _get_message(sqlite_adapter, 26, 300)
    versions = await _get_versions(sqlite_adapter, 26, 300)
    assert message.text == "filled text"
    assert message.edit_date == current_edit_date
    assert len(versions) == 1
    assert versions[0].text == ""
    assert versions[0].date == current_edit_date


@pytest.mark.asyncio
async def test_get_message_versions_returns_dicts(sqlite_adapter):
    await sqlite_adapter.insert_message({"id": 25, "chat_id": 300, "date": datetime(2026, 6, 26, 14, 0), "text": "v1"})
    await sqlite_adapter.update_message_text(300, 25, "v2", datetime(2026, 6, 26, 14, 5))
    await sqlite_adapter.update_message_text(300, 25, "v3", datetime(2026, 6, 26, 14, 10))

    versions = await sqlite_adapter.get_message_versions(300, 25)
    assert len(versions) == 2
    assert versions[0]["message_id"] == 25
    assert versions[0]["chat_id"] == 300
    assert "id" not in versions[0]
    assert "change_hash" not in versions[0]
    # The edit history says when the archive saw a version and which path saw it.
    assert versions[0]["captured_at"] is not None
    assert "source" in versions[0]
    assert "entities" in versions[0]
    assert [version["text"] for version in versions] == ["v2", "v1"]
    assert [version["date"] for version in versions] == [
        datetime(2026, 6, 26, 14, 5),
        datetime(2026, 6, 26, 14, 0),
    ]

    limited_versions = await sqlite_adapter.get_message_versions(300, 25, limit=1)
    assert [version["text"] for version in limited_versions] == ["v2"]


@pytest.mark.asyncio
async def test_get_messages_paginated_includes_version_counts(sqlite_adapter):
    await sqlite_adapter.insert_message({"id": 40, "chat_id": 300, "date": datetime(2026, 6, 26, 15, 0), "text": "v1"})
    await sqlite_adapter.insert_message(
        {"id": 41, "chat_id": 300, "date": datetime(2026, 6, 26, 15, 1), "text": "unchanged"}
    )
    await sqlite_adapter.insert_message(
        {"id": 42, "chat_id": 300, "date": datetime(2026, 6, 26, 15, 2), "text": "text-only"}
    )
    await sqlite_adapter.update_message_text(300, 40, "v2", datetime(2026, 6, 26, 15, 5))
    await sqlite_adapter.update_message_text(300, 40, "v3", datetime(2026, 6, 26, 15, 10))
    await sqlite_adapter.update_message_text(300, 42, "text-only edited", None)

    messages = await sqlite_adapter.get_messages_paginated(300, limit=10)
    counts = {message["id"]: message["version_count"] for message in messages}
    assert counts[40] == 2
    assert counts[41] == 0
    assert counts[42] == 1


@pytest.mark.asyncio
async def test_get_message_versions_by_date_range_filters_version_dates(sqlite_adapter):
    await sqlite_adapter.insert_message({"id": 30, "chat_id": 300, "date": datetime(2026, 6, 25, 14, 0), "text": "old"})
    await sqlite_adapter.insert_message({"id": 31, "chat_id": 300, "date": datetime(2026, 6, 26, 14, 0), "text": "new"})
    await sqlite_adapter.update_message_text(300, 30, "old edited", datetime(2026, 6, 25, 14, 5))
    await sqlite_adapter.update_message_text(300, 31, "new edited", datetime(2026, 6, 26, 14, 5))

    versions = await sqlite_adapter.get_message_versions_by_date_range(
        chat_id=300,
        start_date=datetime(2026, 6, 26),
        end_date=datetime(2026, 6, 27),
    )

    assert [row["message_id"] for row in versions] == [31]


@pytest.mark.asyncio
async def test_update_message_text_reports_outcome(sqlite_adapter):
    await sqlite_adapter.insert_message(
        {"id": 50, "chat_id": 300, "date": datetime(2026, 6, 26, 9, 0), "text": "original"}
    )

    applied = await sqlite_adapter.update_message_text(300, 50, "edited", datetime(2026, 6, 26, 9, 5))
    noop = await sqlite_adapter.update_message_text(300, 50, "edited", datetime(2026, 6, 26, 9, 5))
    missing = await sqlite_adapter.update_message_text(300, 999, "x", datetime(2026, 6, 26, 9, 5))

    assert applied == "applied"
    assert noop == "noop"
    assert missing == "not_found"


@pytest.mark.asyncio
async def test_upsert_preserves_is_pinned_when_absent(sqlite_adapter):
    """Re-backups without pinning data must not reset the pinned flag.

    Regression guard for the _message_conflict_update_values pop: the old
    unconditional upsert reset is_pinned to 0 on every re-scan.
    """
    await sqlite_adapter.insert_message(
        {"id": 51, "chat_id": 300, "date": datetime(2026, 6, 26, 10, 0), "text": "pin me", "is_pinned": 1}
    )

    await sqlite_adapter.insert_message(
        {"id": 51, "chat_id": 300, "date": datetime(2026, 6, 26, 10, 0), "text": "pin me"}
    )

    message = await _get_message(sqlite_adapter, 51, 300)
    assert message.is_pinned == 1


@pytest.mark.asyncio
async def test_upsert_different_text_without_any_edit_date_is_refused(sqlite_adapter):
    """Documented conservative case: differing text with NO edit evidence on either
    side is not applied and records no version (an upsert source must prove
    freshness via edit_date before replacing archived text)."""
    await sqlite_adapter.insert_message(
        {"id": 52, "chat_id": 300, "date": datetime(2026, 6, 26, 11, 0), "text": "archived"}
    )

    await sqlite_adapter.insert_message(
        {"id": 52, "chat_id": 300, "date": datetime(2026, 6, 26, 11, 0), "text": "import text"}
    )

    message = await _get_message(sqlite_adapter, 52, 300)
    versions = await _get_versions(sqlite_adapter, 52, 300)
    assert message.text == "archived"
    assert versions == []


@pytest.mark.asyncio
async def test_version_record_failure_does_not_abort_message_update(sqlite_adapter, monkeypatch):
    """A poisoned version insert is contained by its SAVEPOINT: the text update
    still lands, the failure only costs the history entry."""
    await sqlite_adapter.insert_message(
        {"id": 53, "chat_id": 300, "date": datetime(2026, 6, 26, 12, 0), "text": "original"}
    )

    def _broken_stmt(values):
        raise RuntimeError("simulated version-insert failure")

    monkeypatch.setattr(sqlite_adapter, "_insert_message_version_stmt", _broken_stmt)

    outcome = await sqlite_adapter.update_message_text(300, 53, "edited", datetime(2026, 6, 26, 12, 5))

    message = await _get_message(sqlite_adapter, 53, 300)
    versions = await _get_versions(sqlite_adapter, 53, 300)
    assert outcome == "applied"
    assert message.text == "edited"
    assert versions == []


@pytest.mark.asyncio
async def test_unchanged_reupsert_is_a_semantic_noop(sqlite_adapter):
    """Re-scanning an identical message changes nothing and records nothing
    (the fast path returns before taking the write lock)."""
    data = {
        "id": 54,
        "chat_id": 300,
        "date": datetime(2026, 6, 26, 13, 0),
        "text": "stable",
        "edit_date": datetime(2026, 6, 26, 13, 5),
    }
    await sqlite_adapter.insert_message(data)

    await sqlite_adapter.insert_message(dict(data))

    message = await _get_message(sqlite_adapter, 54, 300)
    versions = await _get_versions(sqlite_adapter, 54, 300)
    assert message.text == "stable"
    assert message.edit_date == datetime(2026, 6, 26, 13, 5)
    assert versions == []


@pytest.mark.asyncio
async def test_peerless_deletion_resolves_only_an_unambiguous_non_channel_chat(sqlite_adapter):
    for chat_id, message_id in ((100, 7), (200, 7), (300, 8), (-1001234567890, 9), (400, 9)):
        await sqlite_adapter.insert_message(
            {"id": message_id, "chat_id": chat_id, "date": datetime(2026, 6, 25, 10, 0), "text": "x"}
        )
    assert await sqlite_adapter.get_chat_id_for_message(7) is None  # two chats share id 7
    assert await sqlite_adapter.get_chat_id_for_message(8) == 300
    assert await sqlite_adapter.get_chat_id_for_message(9) == 400  # a channel is never a candidate
    assert await sqlite_adapter.get_chat_id_for_message(10) is None


@pytest.mark.asyncio
async def test_partial_writer_leaves_columns_it_did_not_supply(sqlite_adapter):
    """A writer that omits a column (an import merge, an edit sync) must not null it."""
    full = {
        "id": 5,
        "chat_id": 100,
        "date": datetime(2026, 6, 25, 10, 0),
        "text": "original",
        "reply_to_msg_id": 3,
        "reply_to_top_id": 2,
        "forward_from_id": 777,
        "raw_data": {"grouped_id": 42},
    }
    await sqlite_adapter.insert_message(full)
    await sqlite_adapter.insert_message({"id": 5, "chat_id": 100, "date": full["date"], "text": "original"})

    message = await _get_message(sqlite_adapter, 5, 100)
    assert (message.reply_to_msg_id, message.reply_to_top_id, message.forward_from_id) == (3, 2, 777)
    assert "grouped_id" in (message.raw_data or "")


@pytest.mark.asyncio
async def test_empty_extras_never_overwrite_archived_extras(sqlite_adapter):
    date = datetime(2026, 6, 25, 10, 0)
    await sqlite_adapter.insert_message({"id": 6, "chat_id": 100, "date": date, "text": "x", "raw_data": {"grouped_id": 9}})
    await sqlite_adapter.insert_message({"id": 6, "chat_id": 100, "date": date, "text": "x", "raw_data": {}})
    assert "grouped_id" in ((await _get_message(sqlite_adapter, 6, 100)).raw_data or "")


# --- Truncated Rich Text Editor reads (text_may_be_truncated) --------------------
#
# A Rich Text Editor tree Telegram delivered cut short (part=True) and that could
# not be completed renders a PREFIX of the message's text. The writer flags such a
# read with `text_may_be_truncated`; when the archived text starts with that
# prefix, the read is the archived text cut short and must not overwrite it.


@pytest.mark.asyncio
async def test_update_message_text_truncated_prefix_is_a_noop(sqlite_adapter):
    """A text that may be truncated and prefixes the archived text is that text cut
    short: the edit is a no-op, the archive keeps its text and edit date, and no
    version is recorded."""
    archived_edit_date = datetime(2026, 6, 26, 12, 0)
    await sqlite_adapter.insert_message(
        {
            "id": 60,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello world, the whole rich text",
            "edit_date": archived_edit_date,
        }
    )

    outcome = await sqlite_adapter.update_message_text(
        300,
        60,
        "Hello world",
        datetime(2026, 6, 26, 12, 30),
        text_may_be_truncated=True,
    )

    message = await _get_message(sqlite_adapter, 60, 300)
    versions = await _get_versions(sqlite_adapter, 60, 300)
    assert outcome == "noop"
    assert message.text == "Hello world, the whole rich text"
    assert message.edit_date == archived_edit_date
    assert versions == []


@pytest.mark.asyncio
async def test_update_message_text_truncated_non_prefix_is_a_normal_edit(sqlite_adapter):
    """A text that may be truncated but does NOT prefix the archived text is a real
    edit: it replaces the text and records the superseded version."""
    archived_text = "Hello world, the whole rich text"
    await sqlite_adapter.insert_message(
        {
            "id": 61,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": archived_text,
            "edit_date": datetime(2026, 6, 26, 12, 0),
        }
    )

    outcome = await sqlite_adapter.update_message_text(
        300,
        61,
        "Something else entirely",
        datetime(2026, 6, 26, 12, 30),
        text_may_be_truncated=True,
    )

    message = await _get_message(sqlite_adapter, 61, 300)
    versions = await _get_versions(sqlite_adapter, 61, 300)
    assert outcome == "applied"
    assert message.text == "Something else entirely"
    assert message.edit_date == datetime(2026, 6, 26, 12, 30)
    assert len(versions) == 1
    assert versions[0].text == archived_text


@pytest.mark.asyncio
async def test_update_message_text_truncated_flag_on_unknown_message_is_not_found(sqlite_adapter):
    """The truncation flag changes nothing for a message the archive does not hold."""
    outcome = await sqlite_adapter.update_message_text(
        300,
        999,
        "Hello world",
        datetime(2026, 6, 26, 12, 30),
        text_may_be_truncated=True,
    )

    assert outcome == "not_found"


@pytest.mark.asyncio
async def test_upsert_truncated_prefix_keeps_archived_text_edit_date_and_formatting(sqlite_adapter):
    """A truncated read that prefixes the archived text must not overwrite it: the
    archive keeps its text, its own edit date and its own (whole) formatting —
    entities, rich_message and raw_text — and no version is recorded."""
    archived_text = "Hello world, the whole rich text"
    archived_edit_date = datetime(2026, 6, 26, 12, 0)
    archived_raw = {
        "entities": [
            {"type": "bold", "offset": 0, "length": 5},
            {"type": "italic", "offset": 6, "length": 5},
        ],
        "rich_message": {"blocks": [{"type": "text", "text": archived_text}]},
        "raw_text": archived_text,
    }
    await sqlite_adapter.insert_message(
        {
            "id": 62,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": archived_text,
            "edit_date": archived_edit_date,
            "raw_data": archived_raw,
        }
    )

    # The re-read carries the partial tree Telegram delivered, plus its own extras.
    await sqlite_adapter.insert_message(
        {
            "id": 62,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello world",
            "edit_date": datetime(2026, 6, 26, 12, 30),
            "raw_data": {
                "entities": [{"type": "bold", "offset": 0, "length": 5}],
                "rich_message": {"blocks": [{"type": "text", "text": "Hello world"}]},
                "grouped_id": 42,
            },
            "text_may_be_truncated": True,
        }
    )

    message = await _get_message(sqlite_adapter, 62, 300)
    versions = await _get_versions(sqlite_adapter, 62, 300)
    raw = json.loads(message.raw_data)
    assert message.text == archived_text
    assert message.edit_date == archived_edit_date
    # The partial tree must not replace the archived whole tree or its entities.
    assert raw["rich_message"] == archived_raw["rich_message"]
    assert raw["entities"] == archived_raw["entities"]
    assert raw["raw_text"] == archived_text
    assert versions == []


@pytest.mark.asyncio
async def test_upsert_truncated_flag_with_non_prefix_text_is_a_normal_edit(sqlite_adapter):
    """The flag only protects a prefix: a truncated read whose text does not prefix
    the archived text is a normal edit that replaces the text."""
    archived_text = "Hello world, the whole rich text"
    await sqlite_adapter.insert_message(
        {
            "id": 63,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": archived_text,
            "edit_date": datetime(2026, 6, 26, 12, 0),
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 63,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Something else entirely",
            "edit_date": datetime(2026, 6, 26, 12, 30),
            "text_may_be_truncated": True,
        }
    )

    message = await _get_message(sqlite_adapter, 63, 300)
    versions = await _get_versions(sqlite_adapter, 63, 300)
    assert message.text == "Something else entirely"
    assert message.edit_date == datetime(2026, 6, 26, 12, 30)
    assert len(versions) == 1
    assert versions[0].text == archived_text


@pytest.mark.asyncio
async def test_upsert_without_truncation_flag_treats_a_shorter_text_as_a_real_edit(sqlite_adapter):
    """Without the flag a shorter text is a genuine edit and replaces the archived
    text (the truncation rule is opt-in, per read)."""
    archived_text = "Hello world, the whole rich text"
    await sqlite_adapter.insert_message(
        {
            "id": 64,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": archived_text,
            "edit_date": datetime(2026, 6, 26, 12, 0),
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 64,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello world",
            "edit_date": datetime(2026, 6, 26, 12, 30),
        }
    )

    message = await _get_message(sqlite_adapter, 64, 300)
    versions = await _get_versions(sqlite_adapter, 64, 300)
    assert message.text == "Hello world"
    assert message.edit_date == datetime(2026, 6, 26, 12, 30)
    assert len(versions) == 1
    assert versions[0].text == archived_text


@pytest.mark.asyncio
async def test_truncated_upsert_is_decided_again_against_the_row_under_the_lock(sqlite_adapter, monkeypatch):
    """The rule is decided twice: once against the lock-free snapshot and once again
    against the row under the lock. A stale snapshot must not decide it — the row
    under the lock is the one that keeps the whole archived text."""
    archived_text = "Hello world, the whole rich text"
    archived_edit_date = datetime(2026, 6, 26, 12, 0)
    archived_raw = {
        "entities": [
            {"type": "bold", "offset": 0, "length": 5},
            {"type": "italic", "offset": 6, "length": 5},
        ],
        "rich_message": {"blocks": [{"type": "text", "text": archived_text}]},
        "raw_text": archived_text,
    }
    await sqlite_adapter.insert_message(
        {
            "id": 65,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": archived_text,
            "edit_date": archived_edit_date,
            "raw_data": archived_raw,
        }
    )

    # A stale copy of the row: an older read whose text is something else entirely.
    stale_row = Message(
        id=65,
        chat_id=300,
        date=datetime(2026, 6, 26, 11, 0),
        text="stale text from an older read",
        edit_date=None,
        raw_data="{}",
    )

    async def _stale_snapshot(*_args):
        return stale_row

    monkeypatch.setattr(sqlite_adapter, "_load_message_snapshot", _stale_snapshot)

    await sqlite_adapter.insert_message(
        {
            "id": 65,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello world",
            "edit_date": datetime(2026, 6, 26, 12, 30),
            "raw_data": {
                "entities": [{"type": "bold", "offset": 0, "length": 5}],
                "rich_message": {"blocks": [{"type": "text", "text": "Hello world"}]},
            },
            "text_may_be_truncated": True,
        }
    )

    message = await _get_message(sqlite_adapter, 65, 300)
    versions = await _get_versions(sqlite_adapter, 65, 300)
    raw = json.loads(message.raw_data)
    assert message.text == archived_text
    assert message.edit_date == archived_edit_date
    assert raw["rich_message"] == archived_raw["rich_message"]
    assert raw["entities"] == archived_raw["entities"]
    assert versions == []


@pytest.mark.asyncio
async def test_upsert_truncated_read_never_fills_formatting_the_archive_lacks(sqlite_adapter):
    """A row archived without a block tree keeps its text and does not take the
    partial tree's formatting: a key the archive lacks is not filled from it."""
    await sqlite_adapter.insert_message(
        {
            "id": 66,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello world",
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 66,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello",
            "edit_date": datetime(2026, 6, 26, 12, 30),
            "raw_data": {
                "entities": [{"type": "bold", "offset": 0, "length": 5}],
                "rich_message": {"blocks": [{"type": "text", "text": "Hello"}], "part": True},
            },
            "text_may_be_truncated": True,
        }
    )

    message = await _get_message(sqlite_adapter, 66, 300)
    raw = json.loads(message.raw_data)
    assert message.text == "Hello world"
    assert "rich_message" not in raw
    assert "entities" not in raw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit_date",
    [
        datetime(2026, 6, 26, 12, 0),
        datetime(2026, 6, 26, 12, 30),
        datetime(2026, 6, 26, 11, 30),
        None,
    ],
    ids=["same edit", "newer edit", "older edit", "no edit date"],
)
async def test_upsert_truncated_read_keeps_the_archived_row_whatever_edit_it_carries(sqlite_adapter, edit_date):
    """A re-read whose tree is still cut short keeps the archived text, edit date
    and formatting whatever edit date the read carries, and records no version."""
    archived_text = "Hello world, the whole rich text"
    archived_edit_date = datetime(2026, 6, 26, 12, 0)
    await sqlite_adapter.insert_message(
        {
            "id": 67,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": archived_text,
            "edit_date": archived_edit_date,
            "raw_data": {"rich_message": {"blocks": [{"type": "text", "text": archived_text}]}},
        }
    )

    await sqlite_adapter.insert_message(
        {
            "id": 67,
            "chat_id": 300,
            "date": datetime(2026, 6, 26, 11, 0),
            "text": "Hello world",
            "edit_date": edit_date,
            "raw_data": {"rich_message": {"blocks": [{"type": "text", "text": "Hello world"}], "part": True}},
            "text_may_be_truncated": True,
        }
    )

    message = await _get_message(sqlite_adapter, 67, 300)
    versions = await _get_versions(sqlite_adapter, 67, 300)
    raw = json.loads(message.raw_data)
    assert message.text == archived_text
    assert message.edit_date == archived_edit_date
    assert raw["rich_message"] == {"blocks": [{"type": "text", "text": archived_text}]}
    assert versions == []


@pytest.mark.asyncio
async def test_deleted_only_lists_kept_deletions_of_that_chat_and_counts_them(sqlite_adapter):
    when = datetime(2026, 6, 26, 16, 0)
    await sqlite_adapter.insert_message({"id": 50, "chat_id": 310, "date": when, "text": "alpha keep"})
    await sqlite_adapter.insert_message({"id": 51, "chat_id": 310, "date": when.replace(minute=1), "text": "alpha gone"})
    await sqlite_adapter.insert_message({"id": 52, "chat_id": 310, "date": when.replace(minute=2), "text": "beta gone"})
    # Same message id in another chat: a list that leaked across chats could not hide behind the id.
    await sqlite_adapter.insert_message({"id": 51, "chat_id": 311, "date": when, "text": "other chat gone"})
    await sqlite_adapter.mark_message_deleted(310, 51, datetime(2026, 6, 27, 9, 30))
    await sqlite_adapter.mark_message_deleted(310, 52, datetime(2026, 6, 26, 16, 10))
    await sqlite_adapter.mark_message_deleted(311, 51, datetime(2026, 6, 27, 9, 30))

    plain = await sqlite_adapter.get_messages_paginated(310, limit=10)
    assert [m["id"] for m in plain] == [52, 51, 50]

    kept = await sqlite_adapter.get_messages_paginated(310, limit=10, deleted_only=True)
    assert [(m["id"], m["is_deleted"]) for m in kept] == [(52, 1), (51, 1)]
    assert all(m["deleted_at"] is not None for m in kept)

    narrowed = await sqlite_adapter.get_messages_paginated(310, limit=10, search="alpha", deleted_only=True)
    assert [m["id"] for m in narrowed] == [51]
    assert await sqlite_adapter.get_messages_paginated(310, limit=10, search="keep", deleted_only=True) == []

    assert (await sqlite_adapter.get_chat_stats(310))["deleted_messages"] == 2
    assert (await sqlite_adapter.get_chat_stats(311))["deleted_messages"] == 1
    assert (await sqlite_adapter.get_chat_stats(999))["deleted_messages"] == 0
