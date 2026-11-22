"""Keep reactions that were taken back: reactions.removed_at.

A reaction that disappeared from a message used to be deleted, so the archive
lost that it ever existed. ``reconcile_reactions`` now stamps the rows of an
emoji a full snapshot no longer holds with ``removed_at`` instead. Live reads
skip stamped rows.

Nullable with no default: every existing row is live (removed_at IS NULL),
which is the correct state before the feature. ADD COLUMN only, so it is a
metadata change on SQLite and PostgreSQL alike, whatever the table size.
Idempotent: a create_all() database already has the column.

Revision ID: 025
Revises: 024
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "025"
down_revision: str | None = "020"  # rechained to "024" at merge
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE_NAME = "reactions"
COLUMN_NAME = "removed_at"


def _has_column(inspector: sa.Inspector) -> bool:
    return COLUMN_NAME in {c["name"] for c in inspector.get_columns(TABLE_NAME)}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if TABLE_NAME not in inspector.get_table_names() or _has_column(inspector):
        return
    op.add_column(TABLE_NAME, sa.Column(COLUMN_NAME, sa.DateTime(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if TABLE_NAME not in inspector.get_table_names() or not _has_column(inspector):
        return
    with op.batch_alter_table(TABLE_NAME) as batch_op:
        batch_op.drop_column(COLUMN_NAME)
