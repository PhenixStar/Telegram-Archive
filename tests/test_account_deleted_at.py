"""The archive records when a Telegram account was first seen deleted.

``account_deleted_at`` is set once from Telethon's ``User.deleted``, on private
chats and on users, and is never cleared or moved. The flag also keeps the
names, username and phone the archive already held.
"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.message_utils import account_deleted

MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261208_029_add_account_deleted_at.py"


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'account-deleted.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


PERSON = {"id": 101, "type": "private", "first_name": "Sample", "last_name": "Person", "username": "sample_user"}
USER = {"id": 7, "first_name": "Sample", "last_name": "Person", "username": "sample_user", "phone": "100", "is_bot": 0}


def test_account_deleted_reads_only_a_real_true_flag():
    assert account_deleted(SimpleNamespace(deleted=True)) is True
    assert account_deleted(SimpleNamespace(deleted=False)) is False
    assert account_deleted(SimpleNamespace(deleted="yes")) is False
    assert account_deleted(SimpleNamespace()) is False
    assert account_deleted(None) is False


async def test_live_chat_and_user_have_no_deletion_time(adapter):
    await adapter.upsert_chat({**PERSON, "account_deleted": False})
    await adapter.upsert_user({**USER, "account_deleted": False})
    assert (await adapter.get_all_chats())[0]["account_deleted_at"] is None
    assert (await adapter.get_chat_by_id(101))["account_deleted_at"] is None
    assert (await adapter.get_user_by_id(7))["account_deleted_at"] is None


async def test_deleted_chat_is_stamped_once_and_keeps_its_names(adapter):
    await adapter.upsert_chat(PERSON)
    gone = {**PERSON, "first_name": None, "last_name": None, "username": None, "account_deleted": True}
    await adapter.upsert_chat(gone)
    first = (await adapter.get_all_chats())[0]
    assert first["account_deleted_at"] is not None
    assert (first["first_name"], first["last_name"], first["username"]) == ("Sample", "Person", "sample_user")

    # A later deleted snapshot keeps the first time; a later live-shaped one never clears it.
    await adapter.upsert_chat(gone)
    await adapter.upsert_chat({**PERSON, "account_deleted": False})
    assert (await adapter.get_all_chats())[0]["account_deleted_at"] == first["account_deleted_at"]


async def test_chat_first_seen_already_deleted_is_stamped_on_insert(adapter):
    await adapter.upsert_chat({"id": 202, "type": "private", "first_name": None, "account_deleted": True})
    assert (await adapter.get_chat_by_id(202))["account_deleted_at"] is not None


async def test_group_is_never_stamped(adapter):
    await adapter.upsert_chat({"id": -300, "type": "group", "title": "Team", "account_deleted": True})
    await adapter.upsert_chat({"id": -300, "type": "group", "title": "Team", "account_deleted": True})
    assert (await adapter.get_chat_by_id(-300))["account_deleted_at"] is None


async def test_deleted_user_is_stamped_once_and_keeps_identity(adapter):
    await adapter.upsert_user(USER)
    gone = {"id": 7, "first_name": None, "last_name": None, "username": None, "phone": None, "is_bot": 0}
    await adapter.upsert_user({**gone, "account_deleted": True})
    first = await adapter.get_user_by_id(7)
    assert first["account_deleted_at"] is not None
    assert (first["first_name"], first["username"], first["phone"]) == ("Sample", "sample_user", "100")

    await adapter.upsert_user({**gone, "account_deleted": True})
    await adapter.upsert_user(USER)
    assert (await adapter.get_user_by_id(7))["account_deleted_at"] == first["account_deleted_at"]


async def test_flag_keeps_names_even_when_the_snapshot_carries_some(adapter):
    # Telegram can send a deleted account with a leftover field; the flag decides.
    await adapter.upsert_user(USER)
    await adapter.upsert_user({**USER, "first_name": "", "last_name": None, "username": "x", "account_deleted": True})
    row = await adapter.get_user_by_id(7)
    assert (row["first_name"], row["username"]) == ("Sample", "sample_user")


async def test_attach_sender_deletions_fills_every_row(adapter):
    await adapter.upsert_user(USER)
    await adapter.upsert_user({**USER, "id": 8, "account_deleted": True})
    rows = [{"id": 1, "sender_id": 7}, {"id": 2, "sender_id": 8}, {"id": 3, "sender_id": None}, {"id": 4, "sender_id": 99}]
    await adapter.attach_sender_deletions(rows)
    assert rows[0]["sender_account_deleted_at"] is None
    assert rows[1]["sender_account_deleted_at"] is not None
    assert rows[2]["sender_account_deleted_at"] is None
    assert rows[3]["sender_account_deleted_at"] is None


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_029", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(conn, table):
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def test_migration_adds_and_removes_the_columns_idempotently(tmp_path):
    migration = _load_migration()
    assert migration.revision == "029" and migration.down_revision == "028"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE chats (id INTEGER PRIMARY KEY, title TEXT)"))
        conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, first_name TEXT)"))
        conn.execute(sa.text("INSERT INTO chats (id, title) VALUES (1, 'kept')"))

    def run(step):
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                step()

    for _ in range(2):  # a re-run changes nothing
        run(migration.upgrade)
        with engine.connect() as conn:
            assert "account_deleted_at" in _columns(conn, "chats")
            assert "account_deleted_at" in _columns(conn, "users")
            assert conn.execute(sa.text("SELECT title, account_deleted_at FROM chats")).one() == ("kept", None)
    for _ in range(2):
        run(migration.downgrade)
        with engine.connect() as conn:
            assert "account_deleted_at" not in _columns(conn, "chats")
            assert "account_deleted_at" not in _columns(conn, "users")
            assert conn.execute(sa.text("SELECT title FROM chats")).scalar_one() == "kept"
