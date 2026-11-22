"""Alembic migrations 021-024: edit_hide, version formatting/source, media_versions, message_snapshots.

Each step is additive only (ADD COLUMN / CREATE TABLE), idempotent, chained
020 -> 021 -> 022 -> 023 -> 024, and keeps existing rows untouched.
"""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_FILES = {
    "021": "20261123_021_add_message_edit_hide.py",
    "022": "20261123_022_add_message_version_entities_source.py",
    "023": "20261123_023_add_media_versions.py",
    "024": "20261123_024_add_message_snapshots.py",
}


def _load(revision: str):
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", _VERSIONS / _FILES[revision])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(conn, func):
    with Operations.context(MigrationContext.configure(conn)):
        func()


def _base_schema(conn):
    conn.execute(
        sa.text(
            "CREATE TABLE messages (id BIGINT NOT NULL, chat_id BIGINT NOT NULL, text TEXT, PRIMARY KEY (id, chat_id))"
        )
    )
    conn.execute(
        sa.text(
            "CREATE TABLE message_versions (id INTEGER PRIMARY KEY, message_id BIGINT NOT NULL, "
            "chat_id BIGINT NOT NULL, text TEXT, date DATETIME NOT NULL, change_hash VARCHAR(64) NOT NULL)"
        )
    )
    conn.execute(sa.text("CREATE TABLE media (id VARCHAR(255) PRIMARY KEY, message_id BIGINT, chat_id BIGINT)"))
    conn.execute(sa.text("INSERT INTO messages (id, chat_id, text) VALUES (1, 100, 'hi')"))
    conn.execute(
        sa.text(
            "INSERT INTO message_versions (message_id, chat_id, text, date, change_hash) "
            "VALUES (1, 100, 'old', '2026-01-01 00:00:00', 'h')"
        )
    )
    conn.execute(sa.text("INSERT INTO media (id, message_id, chat_id) VALUES ('100_1_photo', 1, 100)"))


def test_revision_chain():
    assert [(_load(r).revision, _load(r).down_revision) for r in _FILES] == [
        ("021", "020"),
        ("022", "021"),
        ("023", "022"),
        ("024", "023"),
    ]


def test_no_migration_names_an_account():
    for name in _FILES.values():
        assert "account_id" not in (_VERSIONS / name).read_text()


def test_upgrade_is_additive_idempotent_and_keeps_rows():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _base_schema(conn)
        for _ in range(2):  # the second pass must be a no-op
            for revision in _FILES:
                _run(conn, _load(revision).upgrade)
        inspector = sa.inspect(conn)

        assert {"edit_hide"} <= {c["name"] for c in inspector.get_columns("messages")}
        assert {"entities", "source", "rich_message"} <= {c["name"] for c in inspector.get_columns("message_versions")}
        assert "telegram_file_id" in {c["name"] for c in inspector.get_columns("media")}
        assert "idx_media_versions_message" in {i["name"] for i in inspector.get_indexes("media_versions")}
        assert "idx_message_snapshots_message" in {i["name"] for i in inspector.get_indexes("message_snapshots")}

        assert conn.execute(sa.text("SELECT text, edit_hide FROM messages")).one() == ("hi", None)
        assert conn.execute(sa.text("SELECT text, entities, source FROM message_versions")).one() == ("old", None, None)
        assert conn.execute(sa.text("SELECT id, telegram_file_id FROM media")).one() == ("100_1_photo", None)


@pytest.mark.parametrize("revision", list(_FILES))
def test_downgrade_undoes_its_own_step(revision):
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _base_schema(conn)
        for earlier in _FILES:
            _run(conn, _load(earlier).upgrade)
            if earlier == revision:
                break
        _run(conn, _load(revision).downgrade)
        inspector = sa.inspect(conn)
        tables = inspector.get_table_names()
        if revision == "021":
            assert "edit_hide" not in {c["name"] for c in inspector.get_columns("messages")}
        elif revision == "022":
            assert "source" not in {c["name"] for c in inspector.get_columns("message_versions")}
        elif revision == "023":
            assert "media_versions" not in tables
            assert "telegram_file_id" not in {c["name"] for c in inspector.get_columns("media")}
        else:
            assert "message_snapshots" not in tables
        assert conn.execute(sa.text("SELECT text FROM messages")).scalar_one() == "hi"


def test_models_mirror_the_migrated_schema(tmp_path):
    """create_all() builds the same columns the migrations add."""
    from src.db.models import Base

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    Base.metadata.create_all(engine)
    inspector = sa.inspect(engine)
    assert "edit_hide" in {c["name"] for c in inspector.get_columns("messages")}
    assert {"entities", "source", "rich_message"} <= {c["name"] for c in inspector.get_columns("message_versions")}
    assert "telegram_file_id" in {c["name"] for c in inspector.get_columns("media")}
    assert {"media_versions", "message_snapshots"} <= set(inspector.get_table_names())
