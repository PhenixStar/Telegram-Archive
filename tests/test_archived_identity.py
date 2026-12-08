"""Archived identities survive deleted Telegram snapshots without joining IDs.

Port of upstream PR #636 (GeiserX/Telegram-Archive), adapted to the fork:
one archive per stack (no account_id), SQLite only, and no chat ``ref``.
"""

import pytest
from sqlalchemy import select

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import User


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'archived-identity.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


async def _user_row(adapter, user_id):
    async with adapter.db_manager.async_session_factory() as session:
        user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
        return (user.first_name, user.last_name, user.username, user.phone)


@pytest.mark.parametrize("query", ["Sample Person Example", "sample person", "@sample_user", "@SAMPLE_USER"])
async def test_complete_name_and_handle_search(adapter, query):
    await adapter.upsert_chat(
        {
            "id": 101,
            "type": "private",
            "first_name": "Sample",
            "last_name": "Person Example",
            "username": "sample_user",
        },
    )
    await adapter.upsert_chat({"id": 102, "type": "private", "first_name": "Sample", "last_name": "Person Two"})
    rows = await adapter.get_all_chats(search=query)
    expected = {101, 102} if query == "sample person" else {101}
    assert {row["id"] for row in rows} == expected
    assert await adapter.get_chat_count(search=query) == len(expected)


async def test_deleted_snapshot_preserves_archived_identity(adapter):
    old = {
        "id": 101,
        "type": "private",
        "first_name": "Sample",
        "last_name": "Person Example",
        "username": "sample_user",
    }
    await adapter.upsert_chat(old)
    empty = {**old, "first_name": None, "last_name": None, "username": None, "is_archived": 1}
    await adapter.upsert_chat(empty)
    result = (await adapter.get_all_chats())[0]
    assert result["first_name"] == "Sample"
    assert result["last_name"] == "Person Example"
    assert result["username"] == "sample_user"
    assert result["is_archived"] == 1


async def test_live_name_change_can_remove_username(adapter):
    await adapter.upsert_chat({"id": 123, "type": "private", "first_name": "Before", "username": "old_handle"})
    await adapter.upsert_chat({"id": 123, "type": "private", "first_name": "After", "username": None})
    row = (await adapter.get_all_chats())[0]
    assert row["first_name"] == "After"
    assert row["username"] is None


async def test_author_identity_survives_empty_but_accepts_named_updates(adapter):
    await adapter.upsert_user({"id": 123, "first_name": "Sample", "last_name": "Person", "username": "sample_user"})
    await adapter.upsert_user({"id": 123, "first_name": None, "last_name": None, "username": None, "phone": None})
    assert (await _user_row(adapter, 123))[:3] == ("Sample", "Person", "sample_user")
    await adapter.upsert_user({"id": 123, "first_name": "New", "username": None})
    row = await _user_row(adapter, 123)
    assert row[0] == "New"
    assert row[2] is None


async def test_deleted_snapshot_keeps_archived_phone(adapter):
    named = {"id": 140, "first_name": "Sample", "last_name": "Person", "username": "sample_user", "phone": "15550100"}
    deleted = {"id": 140, "first_name": None, "last_name": None, "username": None, "phone": None}
    await adapter.upsert_chat({**named, "type": "private"})
    await adapter.upsert_chat({**deleted, "type": "private"})
    assert (await adapter.get_all_chats())[0]["phone"] == "15550100"
    await adapter.upsert_user(named)
    await adapter.upsert_user(deleted)
    assert await _user_row(adapter, 140) == ("Sample", "Person", "sample_user", "15550100")


async def test_unnamed_snapshot_with_phone_still_updates_phone(adapter):
    named = {"id": 141, "first_name": "Sample", "last_name": "Person", "username": "sample_user", "phone": "15550100"}
    unnamed = {"id": 141, "first_name": "", "last_name": "", "username": "", "phone": "15550199"}
    await adapter.upsert_chat({**named, "type": "private"})
    await adapter.upsert_chat({**unnamed, "type": "private"})
    row = (await adapter.get_all_chats())[0]
    assert (row["first_name"], row["phone"]) == ("Sample", "15550199")
    await adapter.upsert_user(named)
    await adapter.upsert_user(unnamed)
    assert await _user_row(adapter, 141) == ("Sample", "Person", "sample_user", "15550199")


async def test_first_name_only_snapshot_still_overwrites(adapter):
    named = {"id": 150, "first_name": "Sample", "last_name": "Person", "username": "sample_user"}
    first_only = {"id": 150, "first_name": "Solo", "last_name": None, "username": None}
    await adapter.upsert_chat({**named, "type": "private"})
    await adapter.upsert_chat({**first_only, "type": "private"})
    row = (await adapter.get_all_chats())[0]
    assert (row["first_name"], row["last_name"], row["username"]) == ("Solo", None, None)
    await adapter.upsert_user(named)
    await adapter.upsert_user(first_only)
    assert (await _user_row(adapter, 150))[:3] == ("Solo", None, None)


async def test_partial_update_without_names_clears_username(adapter):
    await adapter.upsert_chat(
        {"id": 151, "type": "private", "first_name": "Sample", "last_name": "Person", "username": "sample_user"},
    )
    await adapter.upsert_chat({"id": 151, "type": "private", "username": None})
    row = (await adapter.get_all_chats())[0]
    assert (row["first_name"], row["last_name"], row["username"]) == ("Sample", "Person", None)
    await adapter.upsert_user({"id": 151, "first_name": "Sample", "last_name": "Person", "username": "sample_user"})
    await adapter.upsert_user({"id": 151, "username": None})
    # The fork's upsert_user refreshes every column it writes, so a partial
    # update also clears the names it does not carry. Only a completely
    # unnamed snapshot keeps the archived identity.
    assert (await _user_row(adapter, 151))[:3] == (None, None, None)


@pytest.mark.parametrize(
    "snapshot",
    [
        {"first_name": None, "last_name": "Person", "username": None},
        {"first_name": None, "last_name": None, "username": "new_handle"},
    ],
)
async def test_snapshot_with_one_identity_field_still_overwrites(adapter, snapshot):
    named = {"id": 160, "first_name": "Sample", "last_name": "Other", "username": "sample_user"}
    await adapter.upsert_chat({**named, "type": "private"})
    await adapter.upsert_chat({"id": 160, "type": "private", **snapshot})
    row = (await adapter.get_all_chats())[0]
    expected = (snapshot["first_name"], snapshot["last_name"], snapshot["username"])
    assert (row["first_name"], row["last_name"], row["username"]) == expected
    await adapter.upsert_user(named)
    await adapter.upsert_user({"id": 160, **snapshot})
    assert (await _user_row(adapter, 160))[:3] == expected


async def test_channel_snapshot_without_names_clears_username(adapter):
    # The listener sends first_name/last_name keys for every chat type, so a
    # channel that drops its public username must not count as a deleted user.
    await adapter.upsert_chat({"id": -1001, "type": "channel", "title": "News", "username": "news"})
    await adapter.upsert_chat(
        {"id": -1001, "type": "channel", "title": "News", "username": None, "first_name": None, "last_name": None},
    )
    row = (await adapter.get_all_chats())[0]
    assert (row["title"], row["username"]) == ("News", None)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # A lone "@" is not an empty handle search that lists every chat with a username.
        ("@", set()),
        # The full name is the trimmed join, so a first-name-only chat reads "Solo", not "Solo ".
        ("Solo ", set()),
        ("100%", {172}),
        ("a_b", {173}),
        ("c\\d", {175}),
    ],
)
async def test_chat_search_edge_queries(adapter, query, expected):
    chats = [
        {"id": 170, "type": "private", "first_name": "Solo", "username": "solo_user"},
        {"id": 171, "type": "group", "title": "1000 members"},
        {"id": 172, "type": "group", "title": "100% match"},
        {"id": 173, "type": "group", "title": "a_b"},
        {"id": 174, "type": "group", "title": "axb cd"},
        {"id": 175, "type": "group", "title": "c\\d"},
    ]
    for chat in chats:
        await adapter.upsert_chat(chat)
    rows = await adapter.get_all_chats(search=query)
    assert {row["id"] for row in rows} == expected
    assert await adapter.get_chat_count(search=query) == len(expected)
