"""Alembic migrations 025 (reactions.removed_at) and 026 (reaction_history + seed)."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M025 = _load("20261123_025_add_reaction_removed_at")
M026 = _load("20261123_026_add_reaction_history")


def _run(conn, func):
    with Operations.context(MigrationContext.configure(conn)):
        func()


def _schema(conn):
    conn.execute(sa.text("CREATE TABLE messages (id BIGINT NOT NULL, chat_id BIGINT NOT NULL, PRIMARY KEY (id, chat_id))"))
    conn.execute(
        sa.text(
            "CREATE TABLE reactions (id INTEGER PRIMARY KEY, message_id BIGINT NOT NULL, chat_id BIGINT NOT NULL, "
            "emoji VARCHAR(50) NOT NULL, user_id BIGINT, count INTEGER, created_at DATETIME)"
        )
    )


def _history(conn):
    return conn.execute(
        sa.text(
            "SELECT message_id, emoji, count, previous_count, observed_at, source FROM reaction_history "
            "ORDER BY message_id, emoji, id"
        )
    ).all()


def test_revision_chain():
    assert M025.revision == "025"
    assert M025.down_revision == "020"  # rechained onto 024 when merged
    assert M026.revision == "026"
    assert M026.down_revision == "025"


def test_025_adds_a_nullable_column_idempotently_and_downgrades():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _schema(conn)
        conn.execute(sa.text("INSERT INTO reactions (message_id, chat_id, emoji, count) VALUES (1, 5, 'x', 2)"))
        _run(conn, M025.upgrade)
        _run(conn, M025.upgrade)
        columns = {c["name"]: c for c in sa.inspect(conn).get_columns("reactions")}
        assert columns["removed_at"]["nullable"] is True
        assert conn.execute(sa.text("SELECT removed_at FROM reactions")).scalar_one() is None
        _run(conn, M025.downgrade)
        assert "removed_at" not in {c["name"] for c in sa.inspect(conn).get_columns("reactions")}


def test_026_creates_the_table_and_seeds_baselines_once():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _schema(conn)
        _run(conn, M025.upgrade)
        conn.execute(
            sa.text(
                "INSERT INTO reactions (message_id, chat_id, emoji, user_id, count, created_at, removed_at) VALUES "
                # Live, per-reactor rows plus a remainder: total 3.
                "(1, 5, 'a', 7, 1, '2026-01-02 00:00:00', NULL),"
                "(1, 5, 'a', NULL, 2, '2026-01-01 00:00:00', NULL),"
                # Taken back: baseline 2 then a removal dated by the latest stamp.
                "(1, 5, 'b', NULL, 2, '2026-01-01 00:00:00', '2026-02-01 00:00:00'),"
                # A stamped row with no count reads as one.
                "(2, 5, 'c', NULL, 0, '2026-01-03 00:00:00', '2026-02-02 00:00:00')"
            )
        )
        _run(conn, M026.upgrade)
        names = {ix["name"] for ix in sa.inspect(conn).get_indexes("reaction_history")}
        assert {M026.MESSAGE_INDEX, M026.TAKEN_BACK_INDEX} <= names
        rows = _history(conn)
        assert [(r.message_id, r.emoji, r.count, r.previous_count, r.source) for r in rows] == [
            (1, "a", 3, None, "baseline"),
            (1, "b", 2, None, "baseline"),
            (1, "b", 0, 2, "baseline"),
            (2, "c", 1, None, "baseline"),
            (2, "c", 0, 1, "baseline"),
        ]
        assert str(rows[0].observed_at).startswith("2026-01-01")
        assert str(rows[2].observed_at).startswith("2026-02-01")

        _run(conn, M026.upgrade)  # a re-run adds nothing
        assert len(_history(conn)) == 5

        _run(conn, M026.downgrade)
        assert "reaction_history" not in sa.inspect(conn).get_table_names()


def test_026_without_messages_does_nothing():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _run(conn, M026.upgrade)
        assert "reaction_history" not in sa.inspect(conn).get_table_names()


def test_026_matches_the_orm_model():
    """A create_all() database and a migrated one have the same columns."""
    from src.db.models import ReactionHistory

    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _schema(conn)
        _run(conn, M025.upgrade)
        _run(conn, M026.upgrade)
        migrated = {c["name"] for c in sa.inspect(conn).get_columns("reaction_history")}
    assert migrated == {c.name for c in ReactionHistory.__table__.columns}
