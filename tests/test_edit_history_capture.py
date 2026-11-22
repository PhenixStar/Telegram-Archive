"""Every edit keeps its text, formatting and source; reaction-only changes are no edit.

Covers the adapter side of the edit-history port: formatting-aware versions,
the frozen change_hash dedup, edit_hide handling, the upsert's formatting and
older-read rules, and the long-rich-message truncation guard.
"""

import json
from datetime import datetime

import pytest
from sqlalchemy import select

from src.db.adapter import DatabaseAdapter
from src.db.adapter_messages import _has_raw_payload, _message_version_hash
from src.db.base import DatabaseManager
from src.db.models import Message, MessageVersion

CHAT = -1001
SENT = datetime(2026, 11, 1, 10, 0)
BOLD = [{"type": "bold", "offset": 0, "length": 5}]
ITALIC = [{"type": "italic", "offset": 0, "length": 5}]


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'edits.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


async def _message(adapter, message_id: int) -> Message:
    async with adapter.db_manager.async_session_factory() as session:
        row = await session.get(Message, (message_id, CHAT))
        assert row is not None
        return row


async def _versions(adapter, message_id: int) -> list[MessageVersion]:
    async with adapter.db_manager.async_session_factory() as session:
        result = await session.execute(
            select(MessageVersion)
            .where(MessageVersion.chat_id == CHAT, MessageVersion.message_id == message_id)
            .order_by(MessageVersion.id)
        )
        return list(result.scalars())


async def _insert(adapter, message_id: int, *, text="hello world", raw_data=None, **extra):
    await adapter.insert_message(
        {"id": message_id, "chat_id": CHAT, "date": SENT, "text": text, "raw_data": raw_data or {}, **extra}
    )


# ---------------------------------------------------------------------------
# Live edits (listener / sync): update_message_text
# ---------------------------------------------------------------------------


async def test_reaction_only_edit_is_no_edit(adapter):
    await _insert(adapter, 1, raw_data={"entities": BOLD, "raw_text": "hello world"})

    outcome = await adapter.update_message_text(
        CHAT, 1, "hello world", datetime(2026, 11, 1, 11, 0), formatting={"entities": BOLD, "raw_text": "hello world"}
    )

    assert outcome == "noop"
    assert (await _message(adapter, 1)).edit_date is None
    assert await _versions(adapter, 1) == []


async def test_formatting_only_edit_keeps_the_old_formatting_as_a_version(adapter):
    await _insert(adapter, 2, raw_data={"entities": BOLD, "raw_text": "hello world", "grouped_id": "7"})
    edited = datetime(2026, 11, 1, 11, 0)

    outcome = await adapter.update_message_text(
        CHAT, 2, "hello world", edited, formatting={"entities": ITALIC, "raw_text": "hello world"}, source="listener"
    )

    assert outcome == "applied"
    row = await _message(adapter, 2)
    assert row.edit_date == edited
    raw = json.loads(row.raw_data)
    assert raw["entities"] == ITALIC
    assert raw["grouped_id"] == "7"  # other extras stay
    [version] = await _versions(adapter, 2)
    assert version.text == "hello world"
    assert json.loads(version.entities) == BOLD
    assert version.source == "listener"
    assert version.date == SENT


async def test_formatting_added_to_a_plain_message_is_an_edit(adapter):
    """An empty list says the text had no formatting, so formatting added later is an edit."""
    await _insert(adapter, 3, raw_data={"entities": []})

    outcome = await adapter.update_message_text(
        CHAT, 3, "hello world", datetime(2026, 11, 1, 11, 0), formatting={"entities": BOLD, "raw_text": "hello world"}
    )

    assert outcome == "applied"
    [version] = await _versions(adapter, 3)
    assert version.entities is None


async def test_unknown_formatting_is_filled_without_a_version(adapter):
    """A row archived before formatting was captured has no entities key: unknown, filled, not versioned."""
    await _insert(adapter, 4, raw_data={"grouped_id": "9"})

    outcome = await adapter.update_message_text(
        CHAT, 4, "hello world", datetime(2026, 11, 1, 11, 0), formatting={"entities": BOLD, "raw_text": "hello world"}
    )

    assert outcome == "noop"
    row = await _message(adapter, 4)
    assert row.edit_date is None
    assert json.loads(row.raw_data) == {"grouped_id": "9", "entities": BOLD, "raw_text": "hello world"}
    assert await _versions(adapter, 4) == []


async def test_hidden_edit_with_other_formatting_is_no_edit(adapter):
    await _insert(adapter, 5, raw_data={"entities": BOLD})

    outcome = await adapter.update_message_text(
        CHAT, 5, "hello world", datetime(2026, 11, 1, 11, 0), edit_hide=1, formatting={"entities": ITALIC}
    )

    assert outcome == "noop"
    assert await _versions(adapter, 5) == []


async def test_same_date_formatting_edit_applies_only_from_the_listener(adapter):
    edited = datetime(2026, 11, 1, 11, 0)
    await _insert(adapter, 6, raw_data={"entities": BOLD}, edit_date=edited)

    assert (
        await adapter.update_message_text(
            CHAT, 6, "hello world", edited, formatting={"entities": ITALIC}, source="sync"
        )
        == "noop"
    )
    assert (
        await adapter.update_message_text(
            CHAT, 6, "hello world", edited, formatting={"entities": ITALIC}, source="listener"
        )
        == "applied"
    )


async def test_two_formatting_edits_in_one_second_both_keep_their_version(adapter):
    """Same text, same date: the frozen hash collides, so the second version is salted with its entities."""
    edited = datetime(2026, 11, 1, 11, 0)
    await _insert(adapter, 7, raw_data={"entities": BOLD}, edit_date=edited)

    await adapter.update_message_text(
        CHAT, 7, "hello world", edited, formatting={"entities": ITALIC}, source="listener"
    )
    underline = [{"type": "underline", "offset": 0, "length": 5}]
    await adapter.update_message_text(
        CHAT, 7, "hello world", edited, formatting={"entities": underline}, source="listener"
    )

    versions = await _versions(adapter, 7)
    assert [json.loads(v.entities) for v in versions] == [BOLD, ITALIC]
    assert versions[0].change_hash == _message_version_hash(CHAT, 7, "hello world", edited)
    assert versions[1].change_hash != versions[0].change_hash


async def test_frozen_hash_still_dedups_rows_from_before_the_formatting_columns(adapter):
    """A stored row with source NULL (pre-022) is the same version: no second row, salted or not."""
    edited = datetime(2026, 11, 1, 11, 0)
    await _insert(adapter, 8, text="old", raw_data={"entities": BOLD})
    async with adapter.db_manager.async_session_factory() as session:
        session.add(
            MessageVersion(
                chat_id=CHAT,
                message_id=8,
                text="old",
                date=SENT,
                change_hash=_message_version_hash(CHAT, 8, "old", SENT),
            )
        )
        await session.commit()

    await adapter.update_message_text(CHAT, 8, "new", edited, formatting={"entities": ITALIC}, source="listener")

    [version] = await _versions(adapter, 8)
    assert version.source is None


async def test_text_edit_writes_the_new_formatting_and_versions_the_old(adapter):
    await _insert(adapter, 9, text="hello world", raw_data={"entities": BOLD, "raw_text": "hello world", "x": 1})
    edited = datetime(2026, 11, 1, 11, 0)

    outcome = await adapter.update_message_text(
        CHAT, 9, "goodbye", edited, edit_hide=0, formatting={"entities": []}, source="sync"
    )

    assert outcome == "applied"
    row = await _message(adapter, 9)
    assert row.text == "goodbye"
    assert row.edit_hide == 0
    assert json.loads(row.raw_data) == {"x": 1, "entities": []}  # stale raw_text gone with its entities
    [version] = await _versions(adapter, 9)
    assert (version.text, json.loads(version.entities), version.source) == ("hello world", BOLD, "sync")


async def test_truncated_rich_text_still_never_replaces_the_archived_text(adapter):
    await _insert(adapter, 10, text="a long rich text that goes on", raw_data={"entities": BOLD})

    outcome = await adapter.update_message_text(
        CHAT,
        10,
        "a long rich",
        datetime(2026, 11, 1, 11, 0),
        text_may_be_truncated=True,
        formatting={"entities": ITALIC},
        source="listener",
    )

    assert outcome == "noop"
    assert (await _message(adapter, 10)).text == "a long rich text that goes on"
    assert await _versions(adapter, 10) == []


async def test_media_replacement_moves_the_edit_date_with_the_same_caption(adapter):
    await _insert(adapter, 11, raw_data={"entities": []})
    edited = datetime(2026, 11, 1, 11, 0)

    outcome = await adapter.update_message_text(
        CHAT, 11, "hello world", edited, formatting={"entities": []}, source="listener", media_changed=True
    )

    assert outcome == "applied"
    assert (await _message(adapter, 11)).edit_date == edited


async def test_a_version_after_a_hidden_edit_is_dated_at_the_send_time(adapter):
    """A hidden edit_date is a reaction, not when the text became current."""
    hidden = datetime(2026, 11, 1, 10, 30)
    await _insert(adapter, 12, text="first", edit_date=hidden, edit_hide=1)

    await adapter.update_message_text(CHAT, 12, "second", datetime(2026, 11, 1, 11, 0), edit_hide=0)

    [version] = await _versions(adapter, 12)
    assert version.date == SENT


# ---------------------------------------------------------------------------
# Re-reads (backup / import): the message upsert
# ---------------------------------------------------------------------------


async def test_backup_read_with_a_newer_formatting_only_edit_keeps_a_version(adapter):
    await _insert(adapter, 20, raw_data={"entities": BOLD, "raw_text": "hello world"})
    edited = datetime(2026, 11, 1, 11, 0)

    await _insert(
        adapter,
        20,
        raw_data={"entities": ITALIC, "raw_text": "hello world"},
        edit_date=edited,
        edit_hide=0,
        version_source="backup",
    )

    row = await _message(adapter, 20)
    assert row.edit_date == edited
    assert json.loads(row.raw_data)["entities"] == ITALIC
    [version] = await _versions(adapter, 20)
    assert json.loads(version.entities) == BOLD
    assert version.source == "backup"


async def test_import_rendering_difference_is_no_edit(adapter):
    await _insert(adapter, 21, raw_data={"entities": BOLD})

    await _insert(
        adapter, 21, raw_data={"entities": ITALIC}, edit_date=datetime(2026, 11, 1, 11, 0), version_source="import"
    )

    row = await _message(adapter, 21)
    assert row.edit_date is None
    assert json.loads(row.raw_data)["entities"] == BOLD  # the archived formatting stays
    assert await _versions(adapter, 21) == []


async def test_backup_read_older_than_a_listener_edit_keeps_its_text_as_a_version(adapter):
    newer = datetime(2026, 11, 1, 12, 0)
    await _insert(adapter, 22, text="newest", edit_date=newer)

    await _insert(adapter, 22, text="older read", keeps_older_text=True, version_source="backup")

    row = await _message(adapter, 22)
    assert row.text == "newest"
    [version] = await _versions(adapter, 22)
    assert (version.text, version.source) == ("older read", "backup")


async def test_upsert_fills_an_unknown_edit_hide_for_the_same_edit(adapter):
    edited = datetime(2026, 11, 1, 11, 0)
    await _insert(adapter, 23, edit_date=edited)
    assert (await _message(adapter, 23)).edit_hide is None

    await _insert(adapter, 23, edit_date=edited, edit_hide=1, version_source="backup")
    assert (await _message(adapter, 23)).edit_hide == 1

    # A known flag beside an unchanged date is never replaced.
    await _insert(adapter, 23, edit_date=edited, edit_hide=0, version_source="backup")
    assert (await _message(adapter, 23)).edit_hide == 1


async def test_an_empty_formatting_list_never_erases_archived_extras(adapter):
    await _insert(adapter, 24, raw_data={"grouped_id": "5", "entities": BOLD})

    await _insert(adapter, 24, raw_data={"entities": []}, version_source="backup")

    assert json.loads((await _message(adapter, 24)).raw_data) == {"grouped_id": "5", "entities": BOLD}


def test_has_raw_payload_treats_an_empty_formatting_list_as_nothing():
    assert not _has_raw_payload('{"entities": []}')
    assert not _has_raw_payload("{}")
    assert _has_raw_payload('{"entities": [], "grouped_id": "1"}')
    assert _has_raw_payload('{"entities": [{"type": "bold"}]}')


# ---------------------------------------------------------------------------
# edit_hide fill helpers (sync pass, backfill-details)
# ---------------------------------------------------------------------------


async def test_fill_edit_hide_only_fills_an_unknown_flag_for_the_same_date(adapter):
    edited = datetime(2026, 11, 1, 11, 0)
    await _insert(adapter, 30, edit_date=edited)

    assert await adapter.fill_edit_hide(CHAT, 30, datetime(2026, 11, 1, 11, 5), 1) is False
    assert await adapter.fill_edit_hide(CHAT, 30, edited, 1) is True
    assert await adapter.fill_edit_hide(CHAT, 30, edited, 0) is False
    assert (await _message(adapter, 30)).edit_hide == 1


async def test_backfill_rows_skip_kept_versions_deleted_and_flagged_rows(adapter):
    edited = datetime(2026, 11, 1, 11, 0)
    await _insert(adapter, 40, edit_date=edited)  # listed
    await _insert(adapter, 41, edit_date=edited, edit_hide=0)  # flag known
    await _insert(adapter, 42)  # never edited
    await _insert(adapter, 43, text="v1")
    await adapter.update_message_text(CHAT, 43, "v2", edited)  # kept version
    async with adapter.db_manager.async_session_factory() as session:
        await session.execute(Message.__table__.update().where(Message.id == 43).values(edit_hide=None))
        await session.commit()
    await _insert(adapter, 44, edit_date=edited, is_deleted=1)  # deleted

    assert await adapter.get_edit_hide_backfill_rows(CHAT) == [(40, edited)]
    assert await adapter.get_unflagged_edit_ids(CHAT) == {40, 43}


async def test_message_dict_carries_edit_hide(adapter):
    await _insert(adapter, 50, edit_date=datetime(2026, 11, 1, 11, 0), edit_hide=1)

    page = await adapter.get_messages_paginated(CHAT, limit=10)

    assert page[0]["edit_hide"] == 1
    assert page[0]["snapshots"] == {}
