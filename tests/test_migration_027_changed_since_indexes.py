"""Alembic migration 027: the changed-since / What changed timestamp indexes.

CREATE INDEX only, guarded both ways, matching the model declarations so a
create_all() database and a migrated one end up with the same indexes.
Also compiles the changed-since selection and the feed's cursor condition for
PostgreSQL, the dialect the suite has no live server for.
"""

import importlib.util
from datetime import datetime
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql

from src.db.adapter_changes import ExportHistoryMixin, _changes_after_cursor
from src.db.models import Base, Message

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_SPEC = importlib.util.spec_from_file_location("m027", _VERSIONS / "20261123_027_add_changed_since_indexes.py")
M027 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(M027)


def _run(conn, func):
    with Operations.context(MigrationContext.configure(conn)):
        func()


def _indexes(conn, table):
    return {index["name"] for index in sa.inspect(conn).get_indexes(table)}


def _schema(conn):
    for table, column in (
        ("messages", "created_at DATETIME, deleted_at DATETIME"),
        ("message_versions", "captured_at DATETIME"),
        ("media_versions", "captured_at DATETIME"),
        ("message_snapshots", "observed_at DATETIME"),
        ("reaction_history", "observed_at DATETIME"),
    ):
        conn.execute(sa.text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, {column})"))
    conn.execute(sa.text("INSERT INTO messages (id, created_at) VALUES (1, '2026-01-01 00:00:00')"))


def test_revision_chain():
    assert M027.revision == "027"
    assert M027.down_revision == "026"


def test_upgrade_creates_every_index_and_keeps_rows():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _schema(conn)
        _run(conn, M027.upgrade)
        for name, table, _column in M027.INDEXES:
            assert name in _indexes(conn, table)
        assert conn.execute(sa.text("SELECT COUNT(*) FROM messages")).scalar() == 1


def test_upgrade_is_idempotent_and_downgrade_removes_only_its_indexes():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _schema(conn)
        conn.execute(sa.text("CREATE INDEX keep_me ON messages (created_at)"))
        _run(conn, M027.upgrade)
        _run(conn, M027.upgrade)
        _run(conn, M027.downgrade)
        _run(conn, M027.downgrade)
        assert _indexes(conn, "messages") == {"keep_me"}


def test_upgrade_skips_missing_tables():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text("CREATE TABLE messages (id INTEGER PRIMARY KEY, created_at DATETIME, deleted_at DATETIME)")
        )
        _run(conn, M027.upgrade)
        assert {"idx_messages_created_at", "idx_messages_deleted_at"} <= _indexes(conn, "messages")


def test_the_models_declare_the_same_indexes():
    for name, table, column in M027.INDEXES:
        declared = {index.name: [c.name for c in index.columns] for index in Base.metadata.tables[table].indexes}
        assert declared.get(name) == [column], name


class _PgAdapter(ExportHistoryMixin):
    class db_manager:  # noqa: N801 - stands in for DatabaseManager's attribute
        _is_sqlite = False


def test_changed_since_compiles_to_one_union_on_postgresql():
    condition = _PgAdapter()._changed_since_condition(datetime(2026, 6, 1))
    sql = str(sa.select(Message.id).where(condition).compile(dialect=postgresql.dialect()))
    assert sql.count("UNION ALL") == 5
    assert "(messages.chat_id, messages.id) IN" in sql


def test_the_cursor_condition_compiles_on_postgresql():
    after = (datetime(2026, 6, 1), "deleted", (-1001, 5))
    condition = _changes_after_cursor("deleted", Message.deleted_at, (Message.chat_id, Message.id), after)
    sql = str(sa.select(Message.id).where(condition).compile(dialect=postgresql.dialect()))
    assert "messages.deleted_at <=" in sql
