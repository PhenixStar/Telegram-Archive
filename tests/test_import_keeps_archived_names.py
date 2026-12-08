"""The importer never replaces names the archive captured.

A person's name in an export is one display string (blank for a deleted
account): it fills a chat or user the archive has no name for, and nothing
else. A group or channel takes a non-blank export title, so a rename reaches
the archive on ``--merge``. Whitespace counts as blank on both sides.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import User as UserRow
from src.telegram_import import TelegramImporter

NAMED = {"id": 201, "type": "private", "first_name": "Sample", "last_name": "Person", "username": "sample_user"}


@pytest.fixture
async def real_adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'import-names.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


def _export(tmp_path: Path, chats: list[dict]) -> str:
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    payload = {"personal_information": {"user_id": 9000, "first_name": "Owner"}, "chats": {"list": chats}}
    (export_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
    return str(export_dir)


def _message(msg_id: int, sender: str | None, sender_id: int) -> dict:
    return {
        "id": msg_id,
        "type": "message",
        "date": f"2024-01-15T10:00:{msg_id:02d}",
        "from": sender,
        "from_id": f"user{sender_id}",
        "text": "sample text",
    }


async def _import(adapter, tmp_path, chats):
    importer = TelegramImporter(adapter, str(tmp_path / "media"))
    return await importer.run(_export(tmp_path, chats), merge=True)


async def test_import_keeps_captured_names_and_fills_only_missing_ones(real_adapter, tmp_path):
    await real_adapter.upsert_chat(NAMED)
    await real_adapter.upsert_chat({"id": -1000000000777, "type": "group", "title": "Captured title"})
    await real_adapter.upsert_chat({"id": -1000000000779, "type": "group", "title": "Kept title"})
    await real_adapter.upsert_user({"id": 201, "first_name": "Sample", "last_name": "Person"})
    await real_adapter.upsert_user({"id": 501, "first_name": None})

    chats = [
        # A deleted account exports with no name; a live one with one display string.
        {"name": None, "type": "personal_chat", "id": 201, "messages": [_message(1, None, 201)]},
        {
            "name": "Export title",
            "type": "private_supergroup",
            "id": 777,
            "messages": [_message(1, "Sample Person", 201), _message(2, "Filled Name", 501), _message(3, "New", 502)],
        },
        # A blank export title never replaces the archived one.
        {"name": "", "type": "private_supergroup", "id": 779, "messages": [_message(1, "Sample Person", 201)]},
    ]
    await _import(real_adapter, tmp_path, chats)

    chat = await real_adapter.get_chat_by_id(201)
    assert (chat["first_name"], chat["last_name"], chat["username"]) == ("Sample", "Person", "sample_user")
    # A group renamed after the last backup takes the export's title.
    assert (await real_adapter.get_chat_by_id(-1000000000777))["title"] == "Export title"
    assert (await real_adapter.get_chat_by_id(-1000000000779))["title"] == "Kept title"
    sender = await real_adapter.get_user_by_id(201)
    assert (sender["first_name"], sender["last_name"]) == ("Sample", "Person")
    assert (await real_adapter.get_user_by_id(501))["first_name"] == "Filled Name"
    assert (await real_adapter.get_user_by_id(502))["first_name"] == "New"


async def test_import_names_a_chat_the_archive_has_no_name_for(real_adapter, tmp_path):
    await real_adapter.upsert_chat({"id": 203, "type": "private"})
    chats = [
        {"name": "Sample Person", "type": "personal_chat", "id": 203, "messages": [_message(1, "Sample", 203)]},
        {"name": "Export title", "type": "private_supergroup", "id": 778, "messages": [_message(1, "Sample", 203)]},
    ]
    await _import(real_adapter, tmp_path, chats)
    assert (await real_adapter.get_chat_by_id(203))["first_name"] == "Sample Person"
    assert (await real_adapter.get_chat_by_id(-1000000000778))["title"] == "Export title"
    async with real_adapter.db_manager.async_session_factory() as session:
        user = (await session.execute(select(UserRow).where(UserRow.id == 203))).scalar_one()
    assert user.first_name == "Sample"


async def test_import_reads_a_whitespace_name_as_blank(real_adapter, tmp_path):
    await real_adapter.upsert_chat({"id": -1000000000781, "type": "group", "title": "Kept title"})
    await real_adapter.upsert_user({"id": 601, "first_name": "   "})
    chats = [
        {
            "name": "   ",
            "type": "private_supergroup",
            "id": 781,
            "messages": [_message(1, "Filled Name", 601), _message(2, None, 602)],
        }
    ]
    await _import(real_adapter, tmp_path, chats)
    # A whitespace export title is blank, so the archived title stays.
    assert (await real_adapter.get_chat_by_id(-1000000000781))["title"] == "Kept title"
    # A whitespace archived name is no name, so the export fills it.
    assert (await real_adapter.get_user_by_id(601))["first_name"] == "Filled Name"
    # A sender the archive does not have is still created, even with no name.
    assert await real_adapter.get_user_by_id(602) is not None


async def test_filling_a_nameless_user_keeps_its_other_identity_columns(real_adapter, tmp_path):
    """upsert_user rewrites username/last_name/phone/is_bot on every call, so
    the fill must carry the archived values of those columns back."""
    await real_adapter.upsert_user({"id": 701, "first_name": None, "username": "handle_kept", "phone": "100", "is_bot": 1})
    chats = [{"name": "Group", "type": "private_supergroup", "id": 782, "messages": [_message(1, "Filled Name", 701)]}]
    await _import(real_adapter, tmp_path, chats)
    user = await real_adapter.get_user_by_id(701)
    assert user["first_name"] == "Filled Name"
    assert (user["username"], user["phone"], user["is_bot"]) == ("handle_kept", "100", 1)
