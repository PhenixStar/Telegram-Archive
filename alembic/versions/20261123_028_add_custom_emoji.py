"""Name every custom emoji the archive saw, so the viewer can draw it.

A reaction made with a custom (premium) emoji is stored as
``custom_<document_id>``, and a custom emoji in message text keeps its
``document_id`` in the entities. Nothing fetched the emoji itself, so the
viewer drew a placeholder for the reaction and the fallback character in text.

``custom_emoji`` holds one row per document id, for every chat: the file is
the same public sticker-set file for everyone. The backup fetches the pending
rows and writes each file once under ``media/_emoji`` (src/custom_emoji.py).

CREATE TABLE only. The ids already stored (reactions, their history and
message entities) are collected by the first backup run after the upgrade,
not here, so the upgrade never scans the message table.

Idempotent: a create_all() database already has the table.

Revision ID: 028
Revises: 026
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "028"
down_revision: str | None = "026"  # rechained to "027" at merge
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE_NAME = "custom_emoji"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if TABLE_NAME in inspector.get_table_names():
        return
    op.create_table(
        TABLE_NAME,
        sa.Column("document_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("file_name", sa.String(length=64), nullable=True),
        sa.Column("mime_type", sa.String(length=100), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("alt", sa.String(length=64), nullable=True),
        sa.Column("text_color", sa.Integer(), server_default="0", nullable=False),
        sa.Column("downloaded", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skip_reason", sa.String(length=16), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("first_seen", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("download_date", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("document_id"),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if TABLE_NAME in inspector.get_table_names():
        op.drop_table(TABLE_NAME)
