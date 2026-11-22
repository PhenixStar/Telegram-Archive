"""Index the six timestamps ``export --changed-since`` and What changed seek on.

An incremental export keeps a message when the archive stored it, saw it
deleted, or added a text version, an earlier media, a poll or preview state or
a reaction state at or after a time (``_changed_since_condition``). None of
those six columns had an index of its own, so the selection tested every
message of the archive, or of the chat. With one index per column, each test
is a range scan over the rows that changed. The What changed feed reads the
same columns newest first (``deleted_at``, ``captured_at``), so it gains too.

Ported from upstream's migration 042; continues the fork's chain. CREATE INDEX
only, no data change. Named explicitly rather than reflected from models.py:
a migration has to keep meaning what it meant when it was written. Guarded
both directions: a create_all() database already has these indexes from the
model declarations.

Revision ID: 027
Revises: 026
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "027"
down_revision: str | None = "026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (index name, table, column)
INDEXES: tuple[tuple[str, str, str], ...] = (
    ("idx_messages_created_at", "messages", "created_at"),
    ("idx_messages_deleted_at", "messages", "deleted_at"),
    ("idx_message_versions_captured_at", "message_versions", "captured_at"),
    ("ix_media_versions_captured_at", "media_versions", "captured_at"),
    ("ix_message_snapshots_observed_at", "message_snapshots", "observed_at"),
    ("ix_reaction_history_observed_at", "reaction_history", "observed_at"),
)


def _live_indexes(inspector: sa.Inspector, table: str) -> set[str]:
    return {index["name"] for index in inspector.get_indexes(table)}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for name, table, column in INDEXES:
        if table in tables and name not in _live_indexes(inspector, table):
            op.create_index(name, table, [column])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for name, table, _column in INDEXES:
        if table in tables and name in _live_indexes(inspector, table):
            op.drop_index(name, table_name=table)
