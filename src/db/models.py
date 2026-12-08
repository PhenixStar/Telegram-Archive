"""
SQLAlchemy ORM models for Telegram Backup.

v6.0.0 - Normalized schema with proper foreign key constraints.
Media data is now stored only in the media table, not duplicated in messages.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from ..message_utils import utcnow_naive


class Base(DeclarativeBase):
    """Base class for all models."""

    pass


class Chat(Base):
    """Chats table - users, groups, channels."""

    __tablename__ = "chats"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str | None] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(255))
    first_name: Mapped[str | None] = mapped_column(String(255))
    last_name: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(50))
    description: Mapped[str | None] = mapped_column(Text)
    participants_count: Mapped[int | None] = mapped_column(Integer)
    is_forum: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # v6.2.0: forum with topics
    is_archived: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # v6.2.0: archived chat
    # Profile photo id this account currently sees for the chat (018). NULL is
    # "no photo" once a sighting exists in avatar_history, else "never recorded".
    avatar_photo_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # When the archive first saw the account behind a private chat reported as
    # deleted by Telegram (029). Set once and never cleared; the names it held
    # before stay in first_name/last_name/username.
    account_deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_synced_message_id: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=func.now()
    )

    # Relationships
    messages: Mapped[list[Message]] = relationship("Message", back_populates="chat", lazy="dynamic")
    sync_status: Mapped[SyncStatus | None] = relationship("SyncStatus", back_populates="chat", uselist=False)
    forum_topics: Mapped[list[ForumTopic]] = relationship("ForumTopic", back_populates="chat", lazy="dynamic")

    __table_args__ = (Index("idx_chats_username", "username"),)


class Message(Base):
    """Messages table - all messages from all chats.

    v6.0.0: media_type, media_id, media_path removed - use media_items relationship instead.
    """

    __tablename__ = "messages"

    # Composite primary key (id, chat_id) - message IDs are only unique within a chat
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("chats.id"), primary_key=True)
    # NOTE: sender_id has no FK constraint because it can be channel/group IDs (not in users table)
    sender_id: Mapped[int | None] = mapped_column(BigInteger)
    # Capture-time snapshot of the sender's display name (immutable once set, see
    # adapter_messages._pending_update_values). Lets the viewer show who sent a
    # message as of capture, independent of later profile-name changes.
    sender_name: Mapped[str | None] = mapped_column(Text)
    date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    text: Mapped[str | None] = mapped_column(Text)
    reply_to_msg_id: Mapped[int | None] = mapped_column(BigInteger)
    reply_to_top_id: Mapped[int | None] = mapped_column(BigInteger)  # v6.2.0: forum topic thread ID
    reply_to_text: Mapped[str | None] = mapped_column(Text)
    forward_from_id: Mapped[int | None] = mapped_column(BigInteger)
    edit_date: Mapped[datetime | None] = mapped_column(DateTime)
    # Telegram's edit_hide flag for the edit_date beside it (021): 1 when Telegram
    # says the edit must not be shown (it bumps edit_date for reaction-only
    # changes), 0 when it shows, NULL when unknown (rows from before 021, imports).
    edit_hide: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # v6.0.0: media_type, media_id, media_path REMOVED - normalized to media table
    raw_data: Mapped[str | None] = mapped_column(Text)  # JSON string
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    is_outgoing: Mapped[int] = mapped_column(Integer, default=0)  # 0 or 1
    is_pinned: Mapped[int] = mapped_column(Integer, default=0)  # 0 or 1 - whether this message is pinned
    is_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # 0 or 1 - deleted on Telegram
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    # v8.0: AI-curated fields — filled by AI assistant on demand or batch
    ai_comment: Mapped[str | None] = mapped_column(Text)  # AI-generated annotation/summary
    ocr_text: Mapped[str | None] = mapped_column(Text)  # OCR extraction from images/documents

    # Relationships
    chat: Mapped[Chat] = relationship("Chat", back_populates="messages")
    # NOTE: sender relationship works via ORM join, no DB-level FK (sender_id can be channel/group IDs)
    sender: Mapped[User | None] = relationship(
        "User",
        back_populates="messages",
        primaryjoin="Message.sender_id == User.id",
        foreign_keys="[Message.sender_id]",
    )
    reactions: Mapped[list[Reaction]] = relationship("Reaction", back_populates="message", lazy="dynamic")
    media_items: Mapped[list[Media]] = relationship("Media", back_populates="message", lazy="selectin")
    versions: Mapped[list[MessageVersion]] = relationship("MessageVersion", back_populates="message", lazy="dynamic")
    media_versions: Mapped[list[MediaVersion]] = relationship(
        "MediaVersion", back_populates="message", lazy="dynamic"
    )
    snapshots: Mapped[list[MessageSnapshot]] = relationship(
        "MessageSnapshot", back_populates="message", lazy="dynamic"
    )

    __table_args__ = (
        Index("idx_messages_chat_id", "chat_id"),
        Index("idx_messages_date", "date"),
        Index("idx_messages_sender_id", "sender_id"),
        # Composite index for fast pagination: WHERE chat_id = ? ORDER BY date DESC
        Index("idx_messages_chat_date_desc", "chat_id", date.desc()),
        # Index for finding pinned messages in a chat
        Index("idx_messages_chat_pinned", "chat_id", "is_pinned"),
        # Index for reply lookups
        Index("idx_messages_reply_to", "chat_id", "reply_to_msg_id"),
        # v6.2.0: Index for topic message lookups in forum chats
        Index("idx_messages_topic", "chat_id", "reply_to_top_id"),
        # 027: ``export --changed-since`` seeks the messages stored or deleted
        # at or after a time; What changed reads deletions newest first.
        Index("idx_messages_created_at", "created_at"),
        Index("idx_messages_deleted_at", "deleted_at"),
    )


class MessageVersion(Base):
    """Earlier versions of edited messages: the text, its formatting, and who saw it.

    ``entities`` is the version's formatting as a JSON list, the shape of
    ``raw_data["entities"]`` (022; NULL for rows from before it and for a text
    with no formatting). ``rich_message`` is a Rich Text Editor message's block
    tree as JSON, the shape of ``raw_data["rich_message"]`` (022). ``source`` is
    the path that wrote the row (022): ``listener``, ``sync``, ``backup`` or
    ``import``; NULL for older rows, which is unknown. Only the listener sees
    each edit as it happens; the other paths read the text current at that
    moment, so edits between two reads leave no row.
    """

    __tablename__ = "message_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    text: Mapped[str | None] = mapped_column(Text)
    date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    change_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive, server_default=func.now())
    entities: Mapped[str | None] = mapped_column(Text)  # JSON string
    source: Mapped[str | None] = mapped_column(String(16))
    rich_message: Mapped[str | None] = mapped_column(Text)  # JSON string

    message: Mapped[Message] = relationship(
        "Message",
        back_populates="versions",
        primaryjoin="and_(MessageVersion.message_id==Message.id, MessageVersion.chat_id==Message.chat_id)",
        foreign_keys="[MessageVersion.message_id, MessageVersion.chat_id]",
    )

    __table_args__ = (
        # NOTE: the CASCADE is inert on SQLite (PRAGMA foreign_keys is off by
        # default) — the explicit MessageVersion deletes in delete_message and
        # delete_chat_and_related_data are the load-bearing cleanup. Keep them
        # in sync with any future message-deletion path.
        ForeignKeyConstraint(
            ["message_id", "chat_id"],
            ["messages.id", "messages.chat_id"],
            name="fk_message_versions_message",
            ondelete="CASCADE",
        ),
        UniqueConstraint("change_hash", name="uq_message_versions_change_hash"),
        Index("idx_message_versions_message_date", "chat_id", "message_id", "date"),
        Index("idx_message_versions_message_captured", "chat_id", "message_id", "captured_at"),
        # 027: ``export --changed-since`` and What changed seek versions by when they were kept.
        Index("idx_message_versions_captured_at", "captured_at"),
    )


class User(Base):
    """Users table - message senders."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    username: Mapped[str | None] = mapped_column(String(255))
    first_name: Mapped[str | None] = mapped_column(String(255))
    last_name: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(50))
    is_bot: Mapped[int] = mapped_column(Integer, default=0)  # 0 or 1
    # When the archive first saw this user reported as deleted by Telegram
    # (029). Set once and never cleared, like chats.account_deleted_at.
    account_deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=func.now()
    )

    # Relationships
    # NOTE: Explicit join because sender_id has no DB-level FK (can contain channel/group IDs)
    messages: Mapped[list[Message]] = relationship(
        "Message",
        back_populates="sender",
        primaryjoin="User.id == Message.sender_id",
        foreign_keys="[Message.sender_id]",
        lazy="dynamic",
    )

    __table_args__ = (Index("idx_users_username", "username"),)


class Media(Base):
    """Media table - downloaded media files.

    v6.0.0: Now the single source of truth for media metadata.
    Foreign key constraint to messages table added.
    """

    __tablename__ = "media"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)  # Telegram file_id
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    type: Mapped[str | None] = mapped_column(String(50))
    file_path: Mapped[str | None] = mapped_column(Text)  # v6.0.0: Changed to Text for long paths
    file_name: Mapped[str | None] = mapped_column(String(255))
    file_size: Mapped[int | None] = mapped_column(BigInteger)
    mime_type: Mapped[str | None] = mapped_column(String(100))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(64))  # SHA-256 hex digest
    downloaded: Mapped[int] = mapped_column(Integer, default=0)  # 0 or 1
    # Why a downloaded=0 row will not download on its own: "oversize"
    # (MAX_MEDIA_SIZE_MB), "filtered" (DOWNLOAD_MEDIA_TYPES /
    # DOWNLOAD_DOCUMENT_MIME_TYPES) or "unavailable" (confirmed gone from
    # Telegram: view-once/timer media, deleted messages). NULL = pending or
    # unclassified. The viewer reads it instead of promising a download.
    skip_reason: Mapped[str | None] = mapped_column(String(16))
    download_date: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    # Telegram's id of the photo or document this row holds (023). ``id`` above
    # is ``{chat_id}_{message_id}_{type}`` and does not change with the file, so
    # it cannot tell a replaced file from the same one. An edit that replaces
    # the media changes this id; the row's earlier values then move to
    # media_versions. NULL for rows from before 023, whose id is read from the
    # file name (stored_media_file_id), and for media with no file.
    telegram_file_id: Mapped[str | None] = mapped_column(String(32))

    # Relationship to message
    message: Mapped[Message | None] = relationship(
        "Message",
        back_populates="media_items",
        primaryjoin="and_(Media.message_id==Message.id, Media.chat_id==Message.chat_id)",
        foreign_keys="[Media.message_id, Media.chat_id]",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "chat_id"], ["messages.id", "messages.chat_id"], name="fk_media_message", ondelete="CASCADE"
        ),
        Index("idx_media_message", "message_id", "chat_id"),
        Index("idx_media_downloaded", "chat_id", "downloaded"),
        Index("idx_media_type", "type"),
        Index("idx_media_content_hash", "content_hash"),
        Index("idx_media_chat_type", "chat_id", "type"),
    )


class MediaVersion(Base):
    """A message's earlier media, kept when an edit replaced the photo or file (023).

    Telegram lets a sender replace a message's media on edit. The ``media`` row
    always holds the current media; before it takes a new file, its values are
    copied here, so the old file and everything known about it stay.

    ``media_id`` is the id the media row had. ``date`` is when this media became
    current, the same value ``message_versions.date`` has for the text shown
    beside it, so the edit history pairs them. ``captured_at`` is when the
    archive saw the replacement, and ``source`` the path that saw it (listener,
    sync or backup). ``first_seen`` is the media row's ``created_at``, and
    ``skip_reason`` the row's reason for not downloading it. Rows are never
    updated, except that a file whose download finished after the replacement
    is filled in.
    """

    __tablename__ = "media_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    media_id: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str | None] = mapped_column(String(50))
    telegram_file_id: Mapped[str | None] = mapped_column(String(32))
    file_path: Mapped[str | None] = mapped_column(Text)
    file_name: Mapped[str | None] = mapped_column(String(255))
    file_size: Mapped[int | None] = mapped_column(BigInteger)
    mime_type: Mapped[str | None] = mapped_column(String(100))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    downloaded: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    download_date: Mapped[datetime | None] = mapped_column(DateTime)
    skip_reason: Mapped[str | None] = mapped_column(String(16))
    first_seen: Mapped[datetime | None] = mapped_column(DateTime)
    date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow_naive)
    source: Mapped[str | None] = mapped_column(String(16))

    message: Mapped[Message] = relationship(
        "Message",
        back_populates="media_versions",
        primaryjoin="and_(MediaVersion.message_id==Message.id, MediaVersion.chat_id==Message.chat_id)",
        foreign_keys="[MediaVersion.message_id, MediaVersion.chat_id]",
    )

    __table_args__ = (
        # Inert on SQLite like message_versions' CASCADE: the explicit deletes
        # in delete_message and the chat cleanup do the work.
        ForeignKeyConstraint(
            ["message_id", "chat_id"],
            ["messages.id", "messages.chat_id"],
            name="fk_media_versions_message",
            ondelete="CASCADE",
        ),
        Index("idx_media_versions_message", "chat_id", "message_id"),
        # 027: ``export --changed-since`` and What changed seek the media replaced at or after a time.
        Index("ix_media_versions_captured_at", "captured_at"),
    )


class MessageSnapshot(Base):
    """A later state of a message's poll or link preview (024).

    ``raw_data["poll"]`` and ``raw_data["webpage"]`` keep the state first
    captured and never change. When a later read shows another state (votes,
    results or closing for a poll; the card's fields for a preview), a row is
    added here. Nothing is written when the state matches the newest one kept.
    Live locations are not followed.

    ``kind`` is ``poll`` or ``preview``. ``payload`` is the whole state as JSON,
    the shape of ``raw_data["poll"]`` or ``raw_data["webpage"]``.
    ``observed_at`` is when the archive saw it, and ``source`` the path that saw
    it: ``listener``, ``sync`` or ``backup``. Rows are never updated.
    """

    __tablename__ = "message_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)  # JSON string
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow_naive)
    source: Mapped[str | None] = mapped_column(String(16))

    message: Mapped[Message] = relationship(
        "Message",
        back_populates="snapshots",
        primaryjoin="and_(MessageSnapshot.message_id==Message.id, MessageSnapshot.chat_id==Message.chat_id)",
        foreign_keys="[MessageSnapshot.message_id, MessageSnapshot.chat_id]",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "chat_id"],
            ["messages.id", "messages.chat_id"],
            name="fk_message_snapshots_message",
            ondelete="CASCADE",
        ),
        Index("idx_message_snapshots_message", "chat_id", "message_id"),
        # 027: ``export --changed-since`` seeks the states observed at or after a time.
        Index("ix_message_snapshots_observed_at", "observed_at"),
    )


class Reaction(Base):
    """Reactions table - message reactions."""

    __tablename__ = "reactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    emoji: Mapped[str] = mapped_column(String(50), nullable=False)
    user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="SET NULL"))
    count: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    # Taken back (025): when a full reaction snapshot no longer holds this
    # emoji, its rows are stamped here instead of being deleted, so the archive
    # keeps that the reaction existed. Live reads (``get_reactions``) skip rows
    # with removed_at set; ``get_removed_reactions`` lists them. A partial
    # (``min``) snapshot never stamps a row.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Relationship to message (composite foreign key)
    message: Mapped[Message] = relationship(
        "Message",
        back_populates="reactions",
        primaryjoin="and_(Reaction.message_id==Message.id, Reaction.chat_id==Message.chat_id)",
        foreign_keys="[Reaction.message_id, Reaction.chat_id]",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "chat_id"], ["messages.id", "messages.chat_id"], name="fk_reaction_message"
        ),
        UniqueConstraint("message_id", "chat_id", "emoji", "user_id", name="uq_reaction"),
        Index("idx_reactions_message", "message_id", "chat_id"),
        Index("idx_reactions_user", "user_id"),
    )


# The rows that record a reaction count going down ("taken back").
REACTION_TAKEN_BACK_WHERE = text("count < previous_count")


class ReactionHistory(Base):
    """Every count the archive observed of one emoji on one message, append-only (026).

    ``reactions`` keeps the current rows of each emoji, and a ``removed_at``
    stamp when it went. A count that dropped without reaching zero overwrote
    the earlier count, and an emoji given again replaced its stamped rows, so
    both earlier states were lost. ``reconcile_reactions`` adds a row here
    whenever an emoji's total count differs from the newest row kept for it.
    ``count`` 0 records that the emoji was taken back completely, and
    ``previous_count`` is the count of the row before it (NULL for the first),
    so a drop reads without a second lookup.

    Rows with ``source`` "baseline" were copied from ``reactions`` when the
    history began (migration 026, or the first reconcile of an emoji that had
    rows and no history). Per-emoji totals only: no reactor ids.
    """

    __tablename__ = "reaction_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    emoji: Mapped[str] = mapped_column(String(50), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_count: Mapped[int | None] = mapped_column(Integer)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow_naive)
    source: Mapped[str | None] = mapped_column(String(16))

    __table_args__ = (
        # Inert on SQLite (foreign keys are not enforced there): the explicit
        # deletes in the message and chat delete paths do the work.
        ForeignKeyConstraint(
            ["message_id", "chat_id"],
            ["messages.id", "messages.chat_id"],
            name="fk_reaction_history_message",
            ondelete="CASCADE",
        ),
        Index("ix_reaction_history_message", "chat_id", "message_id"),
        # 027: ``export --changed-since`` seeks the states observed at or after a time.
        Index("ix_reaction_history_observed_at", "observed_at"),
        # Drops only, newest first, for a future "what changed" feed: the
        # partial index never holds the far more common increases.
        Index(
            "ix_reaction_history_taken_back",
            "observed_at",
            sqlite_where=REACTION_TAKEN_BACK_WHERE,
            postgresql_where=REACTION_TAKEN_BACK_WHERE,
        ),
    )


# Why a custom emoji row holds no file: Telegram left the id out of its answer
# (``unavailable``), the file is none of the three kinds the viewer draws
# (``unsupported``), it is larger than the cap (``oversize``), or every download
# failed (``failed``). NULL while it may still be fetched.
CUSTOM_EMOJI_SKIP_REASONS = ("unavailable", "unsupported", "oversize", "failed")


class CustomEmoji(Base):
    """One custom (premium) emoji the archive saw, and its file (028).

    A reaction made with a custom emoji is stored as ``custom_<document_id>``
    and a custom emoji in text keeps its ``document_id`` in the message
    entities. This table names each such document once, for every chat: the
    file is the same public sticker-set file for everyone. The file lives at
    ``<media>/_emoji/<file_name>``, named after the id, and is written once and
    never replaced (``src/custom_emoji.py``).

    A row is added when the id is first seen and starts pending (``downloaded``
    0, ``skip_reason`` NULL). ``attempts`` counts the fetches that found
    nothing, so an id Telegram never serves stops being asked for.
    """

    __tablename__ = "custom_emoji"

    document_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    file_name: Mapped[str | None] = mapped_column(String(64))
    mime_type: Mapped[str | None] = mapped_column(String(100))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    # The emoji Telegram gives as the custom one's meaning (DocumentAttributeCustomEmoji.alt).
    alt: Mapped[str | None] = mapped_column(String(64))
    # 1 when Telegram tints the emoji with the text colour; the viewer then
    # shows the fallback character (the untinted picture is often unreadable).
    text_color: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    downloaded: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    skip_reason: Mapped[str | None] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive, server_default=func.now())
    download_date: Mapped[datetime | None] = mapped_column(DateTime)


class SyncStatus(Base):
    """Sync status table - tracks backup progress per chat."""

    __tablename__ = "sync_status"

    chat_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("chats.id"), primary_key=True)
    last_message_id: Mapped[int] = mapped_column(BigInteger, default=0)
    last_sync_date: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    # Rotating full pass of SYNC_DELETIONS_EDITS_OLDER_PER_RUN. Progress
    # bookkeeping, not observed archive state, so both move in place.
    # full_sync_cursor: the current pass has checked every older message with an
    # id at or above it and continues below it; NULL starts at the newest one.
    # full_sync_completed_at: when the last pass reached the chat's oldest
    # message; NULL for a chat that never finished one, which goes first.
    full_sync_cursor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    full_sync_completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Relationship
    chat: Mapped[Chat] = relationship("Chat", back_populates="sync_status")


class Metadata(Base):
    """Metadata table - key-value store for app settings."""

    __tablename__ = "metadata"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


class PushSubscription(Base):
    """Push notification subscriptions for Web Push API."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    endpoint: Mapped[str] = mapped_column(Text, nullable=False, unique=True)  # Push service URL
    p256dh: Mapped[str] = mapped_column(String(255), nullable=False)  # Public key
    auth: Mapped[str] = mapped_column(String(255), nullable=False)  # Auth secret
    chat_id: Mapped[int | None] = mapped_column(BigInteger)  # Optional: subscribe to specific chat only
    username: Mapped[str | None] = mapped_column(String(255))  # User who created this subscription
    allowed_chat_ids: Mapped[str | None] = mapped_column(
        Text
    )  # JSON snapshot of user's allowed chats at subscribe time
    user_agent: Mapped[str | None] = mapped_column(String(500))  # Browser info for debugging
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)  # Track activity

    __table_args__ = (Index("idx_push_sub_chat", "chat_id"), Index("idx_push_sub_username", "username"))


class ForumTopic(Base):
    """Forum topics table - topics within forum-enabled chats.

    v6.2.0: Stores topic metadata for forum groups/channels.
    """

    __tablename__ = "forum_topics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    icon_color: Mapped[int | None] = mapped_column(Integer)
    icon_emoji_id: Mapped[int | None] = mapped_column(BigInteger)
    icon_emoji: Mapped[str | None] = mapped_column(String(32))  # Unicode emoji resolved from icon_emoji_id
    is_closed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_pinned: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_hidden: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    date: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())

    # Relationships
    chat: Mapped[Chat] = relationship("Chat", back_populates="forum_topics")

    __table_args__ = (Index("idx_forum_topics_chat", "chat_id"),)


class ChatFolder(Base):
    """Chat folders table - user-created Telegram folders.

    v6.2.0: Stores folder metadata from Telegram dialog filters.
    """

    __tablename__ = "chat_folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    emoticon: Mapped[str | None] = mapped_column(String(50))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())

    # Relationships
    members: Mapped[list[ChatFolderMember]] = relationship(
        "ChatFolderMember", back_populates="folder", cascade="all, delete-orphan"
    )


class ChatFolderMember(Base):
    """Chat folder members table - maps chats to folders.

    v6.2.0: Junction table for many-to-many relationship between folders and chats.
    """

    __tablename__ = "chat_folder_members"

    folder_id: Mapped[int] = mapped_column(Integer, ForeignKey("chat_folders.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)

    # Relationships
    folder: Mapped[ChatFolder] = relationship("ChatFolder", back_populates="members")
    chat: Mapped[Chat] = relationship("Chat")

    __table_args__ = (
        Index("idx_folder_members_chat", "chat_id"),
        Index("idx_folder_members_folder", "folder_id"),
    )


class ViewerAccount(Base):
    """Viewer accounts for multi-user web viewer access control.

    v7.0.0: DB-backed viewer accounts with per-user chat whitelists.
    Master account uses env vars; these are additional restricted viewers.
    """

    __tablename__ = "viewer_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    allowed_chat_ids: Mapped[str | None] = mapped_column(Text)  # JSON array of chat IDs, NULL = all
    is_active: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    no_download: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # v7.2.0
    created_by: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=func.now()
    )


class ViewerAuditLog(Base):
    """Audit log for viewer access and admin operations.

    v7.0.0: Tracks login attempts, admin CRUD, and API access.
    Username is denormalized so audit records survive viewer deletion.
    """

    __tablename__ = "viewer_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # "master" or "viewer"
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    endpoint: Mapped[str | None] = mapped_column(String(255))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())


class ViewerSession(Base):
    """Persistent viewer sessions for web authentication.

    v7.1.0: DB-backed sessions survive container restarts.
    In-memory cache in main.py provides fast lookups; DB is the persistence layer.
    """

    __tablename__ = "viewer_sessions"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # "master", "viewer", or "token"
    allowed_chat_ids: Mapped[str | None] = mapped_column(Text)  # JSON array or NULL = all chats
    # Accounts (backup profile ids) an admin session may manage, JSON array or
    # NULL = unrestricted (019). Persisted so a restart cannot widen an admin.
    allowed_profile_ids: Mapped[str | None] = mapped_column(Text)
    no_download: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # v7.2.0
    source_token_id: Mapped[int | None] = mapped_column(Integer)  # v7.2.0: FK to viewer_tokens.id for revocation
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    last_accessed: Mapped[float] = mapped_column(Float, nullable=False)

    __table_args__ = (
        Index("idx_viewer_sessions_username", "username"),
        Index("idx_viewer_sessions_created_at", "created_at"),
        Index("idx_viewer_sessions_source_token", "source_token_id"),
    )


class ViewerToken(Base):
    """Share tokens for scoped chat access without username/password.

    v7.2.0: Admins create tokens granting time-bound access to specific chats.
    Tokens are hashed (PBKDF2-SHA256) - plaintext shown only at creation.
    """

    __tablename__ = "viewer_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    label: Mapped[str | None] = mapped_column(String(255))
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    token_salt: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    allowed_chat_ids: Mapped[str] = mapped_column(Text, nullable=False)  # JSON array of chat IDs
    is_revoked: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    no_download: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)  # NULL = no expiry
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    use_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())

    __table_args__ = (
        Index("idx_viewer_tokens_created_by", "created_by"),
        Index("idx_viewer_tokens_is_revoked", "is_revoked"),
    )


class BackupProfile(Base):
    """Backup profiles for multi-instance login page selector.

    v11.0.0: Super admin creates profiles; admins are assigned to them.
    Each profile represents a backup instance (local or external URL).
    """

    __tablename__ = "backup_profiles"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # slug: "main", "team-a"
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    icon: Mapped[str] = mapped_column(String(50), default="database", server_default="database")
    color: Mapped[str] = mapped_column(String(20), default="#8774e1", server_default="#8774e1")
    url: Mapped[str | None] = mapped_column(Text)  # external viewer URL, NULL = current instance
    is_active: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_by: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=func.now()
    )


class UserAccount(Base):
    """Unified user accounts for super_admin and admin roles.

    v11.0.0: Replaces env-var-only auth for elevated roles.
    - super_admin: full system access (env var fallback preserved)
    - admin: master-level powers scoped to assigned profiles
    Viewers remain in viewer_accounts for backward compatibility.
    """

    __tablename__ = "user_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # "super_admin" or "admin"
    email: Mapped[str | None] = mapped_column(String(255))  # for future recovery
    display_name: Mapped[str | None] = mapped_column(String(255))
    allowed_profile_ids: Mapped[str | None] = mapped_column(Text)  # JSON array of profile IDs, NULL = all
    is_active: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_by: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_user_accounts_role", "role"),
        Index("idx_user_accounts_username", "username"),
    )


class MessageEmbedding(Base):
    """Vector embeddings for semantic search.

    v9.1.0: Stores Ollama-generated embeddings per message.
    """

    __tablename__ = "message_embeddings"

    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    embedding: Mapped[str] = mapped_column(Text, nullable=False)  # JSON array of floats
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "chat_id"],
            ["messages.id", "messages.chat_id"],
            name="fk_embedding_message",
            ondelete="CASCADE",
        ),
        Index("idx_embeddings_chat", "chat_id"),
    )


class AppSettings(Base):
    """Key-value settings shared between backup and viewer containers.

    v7.2.0: Used for backup schedule override, viewer tracking, and status.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, server_default=func.now()
    )


class AvatarHistory(Base):
    """Every profile photo id seen for a chat, append-only (018, port of upstream #479).

    ``Chat.avatar_photo_id`` is the current pointer; ``upsert_chat`` adds a row
    here whenever it changes. ``photo_id`` NULL records a removal. No unique
    constraint: a photo seen again after another one is a new row. Nothing is
    ever deleted, and the avatar files themselves stay on disk.
    """

    __tablename__ = "avatar_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    photo_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (Index("ix_avatar_history_chat_seen", "chat_id", "seen_at"),)


class GapFillEmpty(Base):
    """A message-id gap the gap-fill already asked Telegram about and found empty (020).

    Deleted messages never come back, so a gap whose exact bounds were fetched
    cleanly with nothing returned stays empty; remembering it stops every
    scheduled run re-asking Telegram about thousands of deleted ranges. The
    bounds are real message ids on both sides, so a gap that later shrinks or
    merges has new bounds and gets checked once more. Only a fetch that finished
    without error is recorded; ``fill-gaps --force`` ignores these rows.
    """

    __tablename__ = "gap_fill_empty"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    gap_start: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    gap_end: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow_naive)
